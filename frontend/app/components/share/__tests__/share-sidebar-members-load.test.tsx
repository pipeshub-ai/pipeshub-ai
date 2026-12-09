import React from 'react';
import { Theme } from '@radix-ui/themes';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import testI18n from '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div>loading</div> }));
vi.mock('@/app/components/team', () => ({ CreateTeamForm: () => null }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));
vi.mock('@/config', async () => ({ useAuthStore: (sel: (s: unknown) => unknown) => sel({ user: { id: 'me' } }) }));
const listUserTeams = vi.hoisted(() => vi.fn());
vi.mock('../api', () => ({ ShareCommonApi: { listUserTeams, getAllUsers: vi.fn(async () => []) } }));

import { ShareSidebar } from '../share-sidebar';
import type { ShareAdapter, SharedMember } from '../types';
import { ErrorType, type ProcessedError } from '@/lib/api/api-error';

const MEMBERS: SharedMember[] = [
  { id: 'u1', type: 'user', name: 'Walter Writer', role: 'WRITER', isOwner: false, isCurrentUser: false },
];

function adapter(overrides: Partial<ShareAdapter> = {}): ShareAdapter {
  return {
    entityType: 'collection',
    entityId: 'kb1',
    sidebarTitle: 'Share Collection',
    supportsRoles: true,
    supportsTeams: true,
    getSharedMembers: vi.fn().mockResolvedValue(MEMBERS),
    share: vi.fn(),
    removeMember: vi.fn(),
    getSharingUsersPaginated: vi.fn().mockResolvedValue({ users: [], totalCount: 0 }),
    ...overrides,
  };
}

const failed = () => screen.queryByText(testI18n.t('shareSidebar.membersLoadFailed'));
const sidebar = (a: ShareAdapter, open = true) => (
  <ShareSidebar open={open} onOpenChange={() => undefined} adapter={a} />
);

beforeEach(() => {
  installBrowserShims();
  listUserTeams.mockReset().mockResolvedValue([]);
});
afterEach(cleanup);

describe('share sidebar members load', () => {
  it('says so when the members cannot be loaded, instead of looking empty', async () => {
    renderInTheme(sidebar(adapter({ getSharedMembers: vi.fn().mockRejectedValue({ message: 'boom' }) })));

    await waitFor(() => expect(failed()).toBeTruthy());
    expect(screen.queryByText(testI18n.t('shareSidebar.noResults'))).toBeNull();
  });

  it('lists the members with no error when they load', async () => {
    renderInTheme(sidebar(adapter()));

    expect(await screen.findByText('Walter Writer')).toBeTruthy();
    expect(failed()).toBeNull();
  });

  it('does not blame the members when only the teams call fails', async () => {
    listUserTeams.mockRejectedValue({ message: 'boom' });
    renderInTheme(sidebar(adapter()));

    expect(await screen.findByText('Walter Writer')).toBeTruthy();
    expect(failed()).toBeNull();
  });

  it('clears the error and any earlier list when reopened', async () => {
    const getSharedMembers = vi.fn().mockResolvedValueOnce(MEMBERS).mockRejectedValueOnce({ message: 'boom' }).mockResolvedValue(MEMBERS);
    const a = adapter({ getSharedMembers });
    const view = renderInTheme(sidebar(a));
    await screen.findByText('Walter Writer');
    const reopen = (open: boolean) => view.rerender(<Theme>{sidebar(a, open)}</Theme>);

    reopen(false);
    reopen(true);
    await waitFor(() => expect(failed()).toBeTruthy());
    expect(screen.queryByText('Walter Writer')).toBeNull();

    reopen(false);
    reopen(true);
    expect(await screen.findByText('Walter Writer')).toBeTruthy();
    expect(failed()).toBeNull();
  });
});

describe('share sidebar members, out of order answers', () => {
  it('keeps the newer list when an earlier read answers last', async () => {
    let answerFirst: (v: SharedMember[]) => void = () => {};
    const OTHER: SharedMember[] = [{ ...MEMBERS[0]!, id: 'u2', name: 'Newer Reader' }];
    const getSharedMembers = vi.fn()
      .mockReturnValueOnce(new Promise<SharedMember[]>((resolve) => { answerFirst = resolve; }))
      .mockResolvedValue(OTHER);
    const a = adapter({ getSharedMembers });
    const view = renderInTheme(sidebar(a));
    const reopen = (open: boolean) => view.rerender(<Theme>{sidebar(a, open)}</Theme>);

    reopen(false);
    reopen(true);
    expect(await screen.findByText('Newer Reader')).toBeTruthy();

    await act(async () => answerFirst(MEMBERS));
    expect(screen.getByText('Newer Reader')).toBeTruthy();
    expect(screen.queryByText('Walter Writer')).toBeNull();
  });
});

describe('share sidebar members after a share, when the item changed', () => {
  it('does not show the earlier item’s members', async () => {
    let refreshA: (v: SharedMember[]) => void = () => {};
    const OLD: SharedMember[] = [{ ...MEMBERS[0]!, id: 'a1', name: 'Old Item Member' }];
    const NEW: SharedMember[] = [{ ...MEMBERS[0]!, id: 'b1', name: 'New Item Member' }];
    const users = { users: [{ id: 'u9', name: 'Pat Picker', email: 'p@x.com', isInOrg: true }], totalCount: 1 };
    const a = adapter({
      entityId: 'kb-a',
      getSharedMembers: vi.fn().mockResolvedValueOnce([])
        .mockReturnValueOnce(new Promise<SharedMember[]>((resolve) => { refreshA = resolve; })),
      share: vi.fn().mockResolvedValue(undefined),
      getSharingUsersPaginated: vi.fn().mockResolvedValue(users),
    });
    const b = adapter({ entityId: 'kb-b', getSharedMembers: vi.fn().mockResolvedValue(NEW) });
    const view = renderInTheme(sidebar(a));

    fireEvent.click(await screen.findByText('Pat Picker'));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    await waitFor(() => expect(a.getSharedMembers).toHaveBeenCalledTimes(2));

    view.rerender(<Theme>{sidebar(b)}</Theme>);
    expect(await screen.findByText('New Item Member')).toBeTruthy();
    await act(async () => refreshA(OLD));
    expect(screen.getByText('New Item Member')).toBeTruthy();
    expect(screen.queryByText('Old Item Member')).toBeNull();
  });
});

describe('share sidebar members, refresh after a share fails', () => {
  it('says the members could not load when the refresh replaced a pending read', async () => {
    let firstRead: (v: SharedMember[]) => void = () => {};
    const users = { users: [{ id: 'u9', name: 'Pat Picker', email: 'p@x.com', isInOrg: true }], totalCount: 1 };
    const a = adapter({
      getSharedMembers: vi.fn()
        .mockReturnValueOnce(new Promise<SharedMember[]>((resolve) => { firstRead = resolve; }))
        .mockRejectedValueOnce({ message: 'boom' }),
      share: vi.fn().mockResolvedValue(undefined),
      getSharingUsersPaginated: vi.fn().mockResolvedValue(users),
    });
    // A failed teams read ends loading while the members read is still out, so Share can run.
    listUserTeams.mockRejectedValue({ message: 'teams down' });
    renderInTheme(sidebar(a));

    fireEvent.click(await screen.findByText('Pat Picker'));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    await waitFor(() => expect(a.getSharedMembers).toHaveBeenCalledTimes(2));
    // The earlier read answers last; it was replaced, so it must not hide the failure.
    await act(async () => firstRead(MEMBERS));
    await waitFor(() => expect(failed()).toBeTruthy());
    expect(screen.queryByText('Walter Writer')).toBeNull();
  });
});

describe('share sidebar members, refresh after a share succeeds', () => {
  it('drops the earlier load failure once the refreshed list arrives', async () => {
    const loadFailed: ProcessedError = { type: ErrorType.SERVER_ERROR, message: 'Server error. Please try again later.', statusCode: 500 };
    const users = { users: [{ id: 'u9', name: 'Pat Picker', email: 'p@x.com', isInOrg: true }], totalCount: 1 };
    const a = adapter({
      getSharedMembers: vi.fn().mockRejectedValueOnce(loadFailed).mockResolvedValueOnce(MEMBERS),
      share: vi.fn().mockResolvedValue(undefined),
      getSharingUsersPaginated: vi.fn().mockResolvedValue(users),
    });
    renderInTheme(sidebar(a));
    await waitFor(() => expect(failed()).toBeTruthy());

    // The suggestions loaded, so sharing still works; its refresh brings the list back.
    fireEvent.click(await screen.findByText('Pat Picker'));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));

    expect(await screen.findByText('Walter Writer')).toBeTruthy();
    expect(failed()).toBeNull();
  });
});

describe('share sidebar, item changed while the share was still running', () => {
  it('does not refresh the earlier item into the new one', async () => {
    let shareDone: () => void = () => {};
    let newRead: (v: SharedMember[]) => void = () => {};
    const OLD: SharedMember[] = [{ ...MEMBERS[0]!, id: 'a1', name: 'Old Item Member' }];
    const NEW: SharedMember[] = [{ ...MEMBERS[0]!, id: 'b1', name: 'New Item Member' }];
    const users = { users: [{ id: 'u9', name: 'Pat Picker', email: 'p@x.com', isInOrg: true }], totalCount: 1 };
    const a = adapter({
      entityId: 'kb-a',
      getSharedMembers: vi.fn().mockResolvedValueOnce([]).mockResolvedValue(OLD),
      share: vi.fn().mockReturnValue(new Promise<void>((resolve) => { shareDone = resolve; })),
      getSharingUsersPaginated: vi.fn().mockResolvedValue(users),
    });
    const b = adapter({
      entityId: 'kb-b',
      getSharedMembers: vi.fn().mockReturnValue(new Promise<SharedMember[]>((resolve) => { newRead = resolve; })),
    });
    const view = renderInTheme(sidebar(a));

    fireEvent.click(await screen.findByText('Pat Picker'));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    await waitFor(() => expect(a.share).toHaveBeenCalled());

    view.rerender(<Theme>{sidebar(b)}</Theme>);
    await act(async () => shareDone());
    await act(async () => newRead(NEW));

    expect(await screen.findByText('New Item Member')).toBeTruthy();
    expect(screen.queryByText('Old Item Member')).toBeNull();
    expect(a.getSharedMembers).toHaveBeenCalledTimes(1);
  });
});
