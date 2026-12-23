/**
 * The suggestions show five people. While fewer than five show, the panel loads the next page of people by itself,
 * until five show or the people run out. Once they are full it loads nothing more, even on scroll: a page would add
 * nobody visible, and loading it anyway made the list bounce through every page.
 */
import React from 'react';
import { Theme } from '@radix-ui/themes';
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

function adapter(
  firstPage: ShareUser[],
  totalCount: number,
  members: SharedMember[] = [],
  laterPage: (page: number) => Promise<ShareUser[]> = async (page) => people(page * 100, 25),
) {
  const getSharingUsersPaginated = vi.fn(async ({ page }: { page: number }) =>
    page === 1 ? { users: firstPage, totalCount } : { users: await laterPage(page), totalCount },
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

const haveAccess = (from: number, count: number): SharedMember[] =>
  people(from, count).map((p) => ({
    id: p.id,
    type: 'user',
    name: `Member ${p.id}`,
    role: 'READER',
    isOwner: false,
    isCurrentUser: false,
  }));

/** Lets the panel run any page load it would start by itself. */
const settle = () => new Promise((resolve) => setTimeout(resolve, 50));

describe('share panel: loading more people', () => {
  it('loads no further page once five suggestions show, even on scroll', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await screen.findByText('Person 1');
    expect(screen.queryByText('Person 6')).toBeNull();

    for (let i = 0; i < 3; i++) fireEvent.scroll(scrollBody('Person 1'));

    await settle();
    expect(getSharingUsersPaginated).toHaveBeenCalledTimes(1);
    expect(screen.queryByText('Loading more users...')).toBeNull();
  });

  it('loads the next page without a scroll while fewer than five suggestions show', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 3), 30);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);

    expect(await screen.findByText('Person 200')).toBeTruthy();
    expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2);
    expect(getSharingUsersPaginated.mock.calls[1][0]).toMatchObject({ page: 2 });
  });

  it('loads page after page by itself while everyone on them already has access, then stops at five', async () => {
    const pages: Record<number, ShareUser[]> = { 2: people(26, 25), 3: people(51, 25), 4: people(76, 25) };
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200, haveAccess(1, 52), async (page) => pages[page]);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);

    expect(await screen.findByText('Person 53')).toBeTruthy();
    for (const n of [54, 55, 56, 57]) expect(screen.getByText(`Person ${n}`)).toBeTruthy();
    await settle();
    expect(getSharingUsersPaginated.mock.calls.map(([q]) => q.page)).toEqual([1, 2, 3]);
  });

  it('stops after the last page when everyone already has access', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 50, haveAccess(1, 50), async () => people(26, 25));
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);

    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2));
    await settle();
    expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2);
    expect(screen.queryByText('Suggested members')).toBeNull();
  });

  it('stops loading by itself after a page that fails', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200, haveAccess(1, 25), async () => {
      throw new Error('boom');
    });
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);

    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2));
    await settle();
    expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2);
  });

  it('asks for a page that failed again when the reader scrolls, keeping everyone on it', async () => {
    let failed = false;
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200, haveAccess(1, 25), async (page) => {
      if (!failed) {
        failed = true;
        throw new Error('boom');
      }
      return people(page * 100, 25);
    });
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2));
    await settle();

    fireEvent.scroll(scrollBody('Member u1'));

    expect(await screen.findByText('Person 200')).toBeTruthy();
    expect(getSharingUsersPaginated.mock.calls.map(([q]) => q.page)).toEqual([1, 2, 2]);
  });

  it('keeps the loaded people when a suggestion is picked with no search typed', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 25, haveAccess(1, 15));
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await screen.findByText('Person 16');

    fireEvent.click(screen.getByText('Person 16'));
    fireEvent.click(await screen.findByText('Person 17'));

    expect(await screen.findByText('Person 22')).toBeTruthy();
    // Past the search box's debounce, so a search started by the pick would have been sent.
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(getSharingUsersPaginated).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Person 18')).toBeTruthy();
  });

  it('searches again from page 1 when a pick clears a typed search', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await screen.findByText('Person 1');

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Person' } });
    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2));
    fireEvent.click(await screen.findByText('Person 2'));

    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(3));
    expect(getSharingUsersPaginated.mock.calls[2][0]).toMatchObject({ page: 1, search: undefined });
  });
});

describe('share panel: picks, removals, shares and reopening', () => {
  const pages = (page: number) => people(page * 100, 25);

  it('keeps the loaded people after sharing, without loading them again', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 25, haveAccess(1, 15));
    a.getSharedMembers = vi.fn().mockResolvedValueOnce(haveAccess(1, 15)).mockResolvedValue(haveAccess(1, 16));
    a.share = vi.fn().mockResolvedValue(undefined);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    fireEvent.click(await screen.findByText('Person 16'));

    fireEvent.click(screen.getByRole('button', { name: 'Share' }));

    await waitFor(() => expect(a.share).toHaveBeenCalledTimes(1));
    expect(await screen.findByText('Member u16')).toBeTruthy();
    // Past the search box's debounce, so a search started by the share would have been sent.
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(getSharingUsersPaginated).toHaveBeenCalledTimes(1);
    expect(screen.getByText('Person 17')).toBeTruthy();
    expect(screen.queryByText('Person 16')).toBeNull();
  });

  it('clears text typed while a share was still being sent', async () => {
    const { a } = adapter(people(1, 25), 25, haveAccess(1, 15));
    let finishShare: () => void = () => {};
    a.share = vi.fn(() => new Promise<void>((resolve) => (finishShare = resolve)));
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    fireEvent.click(await screen.findByText('Person 16'));
    fireEvent.click(screen.getByRole('button', { name: 'Share' }));
    await waitFor(() => expect(a.share).toHaveBeenCalledTimes(1));

    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Person 2' } });
    expect(screen.getByRole('textbox')).toHaveProperty('value', 'Person 2');
    finishShare();

    await waitFor(() => expect(screen.getByRole('textbox')).toHaveProperty('value', ''));
  });

  it('brings a removed pick back into the suggestions without loading', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 25, haveAccess(1, 15));
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    fireEvent.click(await screen.findByText('Person 16'));
    await screen.findByText('Person 21');

    fireEvent.click(screen.getByRole('button', { name: 'Remove person16@example.com' }));

    expect(await screen.findByText('Person 16')).toBeTruthy();
    await settle();
    expect(getSharingUsersPaginated).toHaveBeenCalledTimes(1);
  });

  it('searches page 1 again when typed text is deleted by hand', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200);
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await screen.findByText('Person 1');
    const box = screen.getByRole('textbox');

    fireEvent.change(box, { target: { value: 'Per' } });
    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2));
    fireEvent.change(box, { target: { value: '' } });

    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(3));
    expect(getSharingUsersPaginated.mock.calls[1][0]).toMatchObject({ page: 1, search: 'Per' });
    expect(getSharingUsersPaginated.mock.calls[2][0]).toMatchObject({ page: 1, search: undefined });
  });

  it('ends with five suggestions and no extra pages when someone is picked while a page is loading', async () => {
    let release: () => void = () => undefined;
    const held = new Promise<void>((resolve) => {
      release = resolve;
    });
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200, haveAccess(1, 22), async (page) => {
      await held;
      return pages(page);
    });
    renderInTheme(<ShareSidebar open onOpenChange={() => undefined} adapter={a} />);
    await screen.findByText('Person 23');
    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(2));

    fireEvent.click(screen.getByText('Person 23'));
    release();

    expect(await screen.findByText('Person 202')).toBeTruthy();
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(getSharingUsersPaginated.mock.calls.map(([q]) => q.page)).toEqual([1, 2]);
    for (const n of [24, 25, 200, 201, 202]) expect(screen.getByText(`Person ${n}`)).toBeTruthy();
    expect(screen.queryByText('Person 203')).toBeNull();
  });

  it('starts from page 1 and fills the suggestions again after closing and reopening', async () => {
    const { a, getSharingUsersPaginated } = adapter(people(1, 25), 200, haveAccess(1, 25), async (page) => pages(page));
    const sidebar = (open: boolean) => <ShareSidebar open={open} onOpenChange={() => undefined} adapter={a} />;
    const view = renderInTheme(sidebar(true));
    await screen.findByText('Person 200');

    view.rerender(<Theme>{sidebar(false)}</Theme>);
    view.rerender(<Theme>{sidebar(true)}</Theme>);

    await waitFor(() => expect(getSharingUsersPaginated).toHaveBeenCalledTimes(4));
    expect(await screen.findByText('Person 200')).toBeTruthy();
    await settle();
    expect(getSharingUsersPaginated.mock.calls.map(([q]) => q.page)).toEqual([1, 2, 1, 2]);
  });
});

