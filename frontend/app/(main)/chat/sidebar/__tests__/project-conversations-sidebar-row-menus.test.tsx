/**
 * The project rail with its real rows, menus and words: both sections read their real titles ("Shared chats" and
 * "Your chats" in the en-US strings), and the row menu works the same from each of them.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { readFileSync } from 'node:fs';
import { join } from 'node:path';
import testI18n from '@/lib/__tests__/test-i18n';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';

installMemoryStorage();

const h = vi.hoisted(() => ({
  get: vi.fn(),
  listConversations: vi.fn(),
  setConversationProject: vi.fn(),
  archiveConversation: vi.fn(),
  restoreConversation: vi.fn(),
  renameConversation: vi.fn(),
  deleteConversation: vi.fn(),
  router: { push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() },
}));

vi.mock('next/navigation', () => ({
  useRouter: () => h.router,
  useSearchParams: () => new URLSearchParams(''),
  usePathname: () => '/chat/',
}));
vi.mock('@/lib/hooks/use-is-mobile', async (importActual) => ({
  ...(await importActual<typeof import('@/lib/hooks/use-is-mobile')>()),
  useIsMobile: () => false,
  useIsBelowDesktop: () => false,
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/chat/utils/current-user-id', () => ({ getCurrentUserId: () => 'u-me' }));
vi.mock('../header', () => ({ ChatSidebarHeader: () => null }));
vi.mock('@/app/(main)/components/getting-started/getting-started-card', () => ({ GettingStartedCard: () => null }));
vi.mock('@/chat/api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/api')>()),
  ChatApi: {
    archiveConversation: h.archiveConversation,
    restoreConversation: h.restoreConversation,
    renameConversation: h.renameConversation,
    deleteConversation: h.deleteConversation,
  },
}));
vi.mock('@/chat/project-api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/project-api')>()),
  ProjectApi: { get: h.get, listConversations: h.listConversations, setConversationProject: h.setConversationProject },
}));

const { useChatStore } = await import('@/chat/store');
const { useUserStore } = await import('@/lib/store/user-store');
const { useFeatureFlagsStore } = await import('@/lib/store/feature-flags-store');
const { clearSessionCache } = await import('@/lib/api/session-cache');
const { ProjectConversationsSidebar } = await import('../project-conversations-sidebar');

const ME = 'u-me';

function row(id: string, title: string, isShared: boolean) {
  const now = new Date().toISOString();
  return {
    _id: id,
    title,
    sessionType: 'chat',
    userId: ME,
    initiator: ME,
    isShared,
    isArchived: false,
    status: 'Complete',
    lastActivityAt: Date.now(),
    projectVisibility: 'private',
    createdAt: now,
    updatedAt: now,
  };
}

const ROWS = { shared: [row('c-shared', 'Launch review', true)], own: [row('c-own', 'Draft notes', false)] };

let projectNo = 0;
let projectId = '';

const section = (name: string) => screen.getByRole('group', { name });

async function choose(title: string, item: string) {
  const link = screen.getByRole('link', { name: title });
  const rowEl = link.parentElement as HTMLElement;
  fireEvent.mouseEnter(rowEl);
  const trigger = within(rowEl).getByRole('button', { name: `Actions for ${title}` });
  await act(async () => {
    trigger.focus();
    trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  });
  const menuItems = screen.getAllByRole('menuitem').map((el) => el.textContent);
  await act(async () => {
    fireEvent.click(screen.getByRole('menuitem', { name: item }));
  });
  return menuItems;
}

beforeEach(() => {
  installBrowserShims();
  vi.clearAllMocks();
  clearSessionCache();
  useChatStore.getState().reset();
  useUserStore.setState({ profile: { userId: ME } as never });
  useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never);
  projectId = `p-menus-${++projectNo}`;
  h.get.mockResolvedValue({ _id: projectId, name: 'Launch plan', color: '#f00' });
  h.listConversations.mockImplementation((_p: string, params: { section: keyof typeof ROWS }) =>
    Promise.resolve({
      conversations: ROWS[params.section],
      pagination: { page: 1, limit: 10, totalCount: 1, totalPages: 1 },
    }),
  );
  for (const fn of [h.setConversationProject, h.archiveConversation, h.restoreConversation, h.renameConversation, h.deleteConversation]) {
    fn.mockResolvedValue(undefined);
  }
});
afterEach(() => {
  cleanup();
  window.history.replaceState(null, '', '/');
});

const renderRail = () => renderInTheme(<ProjectConversationsSidebar projectId={projectId} />);

describe('the project rail with its real rows', () => {
  it('names its sections with their real titles, shared first', async () => {
    // The en-US source strings, as the file has them.
    const { chat } = JSON.parse(readFileSync(join(process.cwd(), 'lib/i18n/locales/en-US.json'), 'utf8'));
    expect(chat.sharedChats).toBe('Shared chats');
    expect(chat.yourChats).toBe('Your chats');
    // The words the app shows for the two keys (an override may brand the shared one).
    const sharedTitle = testI18n.t('chat.sharedChats');
    const yourTitle = testI18n.t('chat.yourChats');
    expect(sharedTitle).not.toBe('chat.sharedChats');
    expect(yourTitle).toBe('Your chats');

    renderRail();

    await waitFor(() => expect(within(section(sharedTitle)).getByRole('link', { name: 'Launch review' })).toBeTruthy());
    expect(within(section(yourTitle)).getByRole('link', { name: 'Draft notes' })).toBeTruthy();
    expect(within(section(sharedTitle)).getByText(sharedTitle)).toBeTruthy();
    expect(within(section(yourTitle)).getByText(yourTitle)).toBeTruthy();
    const groups = screen.getAllByRole('group').map((el) => el.getAttribute('aria-label'));
    expect(groups.indexOf(sharedTitle)).toBeLessThan(groups.indexOf(yourTitle));
  });

  it('offers the same menu in both sections, and each action reaches its own chat', async () => {
    renderRail();
    await waitFor(() => expect(screen.getByRole('link', { name: 'Draft notes' })).toBeTruthy());

    // Rename, from Your chats.
    const ownItems = await choose('Draft notes', 'Rename');
    const field = await screen.findByRole('textbox', { name: 'New name' });
    fireEvent.change(field, { target: { value: 'Final notes' } });
    await act(async () => {
      fireEvent.keyDown(field, { key: 'Enter' });
      field.blur();
    });
    await waitFor(() => expect(h.renameConversation).toHaveBeenCalledWith('c-own', 'Final notes'));

    // Remove from project, from the shared section.
    const sharedItems = await choose('Launch review', 'Remove from project');
    await waitFor(() => expect(h.setConversationProject).toHaveBeenCalledWith('c-shared', null, expect.anything()));

    for (const items of [ownItems, sharedItems]) {
      expect(items).toEqual(expect.arrayContaining(['Rename', 'Move to project', 'Remove from project', 'Archive', 'Delete']));
    }
    expect(sharedItems).toEqual(ownItems);
  });

  it('archives a chat from the shared section', async () => {
    renderRail();
    await waitFor(() => expect(screen.getByRole('link', { name: 'Launch review' })).toBeTruthy());

    await choose('Launch review', 'Archive');

    await waitFor(() => expect(h.archiveConversation).toHaveBeenCalledWith('c-shared'));
    expect(h.archiveConversation).toHaveBeenCalledTimes(1);
  });

  it('a refused archive brings the row back where it was', async () => {
    let refuse: () => void = () => {};
    h.archiveConversation.mockReturnValue(new Promise<void>((_resolve, reject) => (refuse = () => reject(new Error('500')))));
    renderRail();
    await waitFor(() => expect(screen.getByRole('link', { name: 'Launch review' })).toBeTruthy());

    await choose('Launch review', 'Archive');
    expect(screen.queryByRole('link', { name: 'Launch review' })).toBeNull();

    await act(async () => refuse());
    expect(within(section(testI18n.t('chat.sharedChats'))).getByRole('link', { name: 'Launch review' })).toBeTruthy();
  });

  it.each(['Archive', 'Delete'])('%s of the chat open in the page goes back to the project', async (action) => {
    window.history.replaceState(null, '', `/chat/?projectId=${projectId}&conversationId=c-own`);
    renderRail();
    await waitFor(() => expect(screen.getByRole('link', { name: 'Draft notes' })).toBeTruthy());

    await choose('Draft notes', action);
    if (action === 'Delete') {
      const dialog = await screen.findByRole('dialog');
      fireEvent.change(within(dialog).getByRole('textbox'), { target: { value: 'DELETE' } });
      await act(async () => {
        fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' }));
      });
    }

    await waitFor(() => expect(h.router.replace).toHaveBeenCalledWith(`/chat/?projectId=${projectId}`));
  });
});
