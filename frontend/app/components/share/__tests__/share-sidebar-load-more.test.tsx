/**
 * The suggestions show five people. Scrolling the panel loads another page of people only while fewer than five
 * show: once they are full, a page adds nobody visible, and loading it anyway made the list bounce through every page.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div>loading</div> }));
vi.mock('@/app/components/team', () => ({ CreateTeamForm: () => null }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }));
vi.mock('@/config', async () => ({ useAuthStore: (sel: (s: unknown) => unknown) => sel({ user: { id: 'me' } }) }));
const listUserTeams = vi.hoisted(() => vi.fn());
vi.mock('../api', () => ({ ShareCommonApi: { listUserTeams, getAllUsers: vi.fn(async () => []) } }));

import { ShareSidebar } from '../share-sidebar';
import type { ShareAdapter, SharedMember, ShareUser } from '../types';

const people = (from: number, count: number): ShareUser[] =>
  Array.from({ length: count }, (_, i) => ({
    id: `u${from + i}`,
    name: `Person ${from + i}`,
    email: `person${from + i}@example.com`,
    isInOrg: true,
  }));

function adapter(firstPage: ShareUser[], totalCount: number, members: SharedMember[] = []) {
  const getSharingUsersPaginated = vi.fn(async ({ page }: { page: number }) =>
    page === 1 ? { users: firstPage, totalCount } : { users: people(page * 100, 25), totalCount },
  );
  const a: ShareAdapter = {
    entityType: 'collection',
    entityId: 'kb1',
    sidebarTitle: 'Share Collection',
    supportsRoles: true,
    supportsTeams: true,
    getSharedMembers: vi.fn().mockResolvedValue(members),
    share: vi.fn(),
    removeMember: vi.fn(),
    getSharingUsersPaginated,
  };
  return { a, getSharingUsersPaginated };
}

/** The panel's scrolling body; jsdom reports no sizes, so every scroll reads as reaching the bottom. */
const scrollBody = (name: string) => {
  const el = screen.getByText(name).closest('[style*="overflow: auto"]');
  if (!el) throw new Error('no scrolling body');
  return el;
};

beforeEach(() => {
  installBrowserShims();
  listUserTeams.mockReset().mockResolvedValue([]);
});
afterEach(cleanup);

describe('share panel: loading more people on scroll', () => {
  it('loads no further page once five suggestions show', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await screen.findByText('Person 1');
    expect(screen.queryByText('Person 6')).toBeNull();

    for (let i = 0; i < 3; i++) fireEvent.scroll(scrollBody('Person 1'));

    await new Promise((resolve) => setTimeout(resolve, 50));
    expect(getSharingUsersPaginated).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Loading more users...')).toBeNull();
  });

  it('loads the next page while fewer than five suggestions show', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 3), 30);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await screen.findByText('Person 3');

    fireEvent.scroll(scrollBody('Person 1'));

    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2));
    expect(getSharingUsersPaginated.mock.calls[1][0]).toMatchObject({ page: 2 });
    expect(await screen.findByText('Person 200')).toBeTruthy();
  });

  it('loads the next page when people who already have access fill most of a full page', async () => {
    const members: SharedMember[] = people(1, 22).map((p) => ({
      id: p.id,
      type: 'user',
      name: `Member ${p.id}`,
      role: 'READER',
      isOwner: false,
      isCurrentUser: false,
    }));
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200, members);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await screen.findByText('Person 25');
    expect(screen.queryByText('Person 1')).toBeNull();

    fireEvent.scroll(scrollBody('Person 23'));

    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2));
    expect(getSharingUsersPaginated.mock.calls[1][0]).toMatchObject({ page: 2 });
  });
});
