import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const h = vi.hoisted(() => ({
  t: (key: string) => key,
  get: vi.fn(),
  listConversations: vi.fn(),
  post: vi.fn(),
  // Who is signed in, as the rail reads it when a load starts and when it lands.
  uid: 'u-me',
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/chat',
  useSearchParams: () => new URLSearchParams(''),
}));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: h.t, i18n: { language: 'en-US' } }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/chat-star-icon', () => ({ ChatStarIcon: () => null }));
vi.mock('@/app/components/sidebar', () => ({
  SidebarBase: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
  ICON_SIZE_DEFAULT: 16,
  ELEMENT_HEIGHT: 32,
}));
vi.mock('@/config', async () => {
  const { defaultChatSlots, defaultChatExtension } = await vi.importActual<
    typeof import('@/app/(main)/chat/chat-extension')
  >('@/app/(main)/chat/chat-extension');
  return { ChatSidebarFooter: () => null, chatSlots: defaultChatSlots, chatExtension: defaultChatExtension };
});
vi.mock('@/chat/utils/current-user-id', () => ({ getCurrentUserId: () => h.uid }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/lib/navigation', () => ({
  Link: ({ children }: { children: React.ReactNode }) => <a>{children}</a>,
}));
vi.mock('../header', () => ({ ChatSidebarHeader: () => null }));
vi.mock('../sidebar-item', () => ({
  SidebarItem: ({ label, onClick }: { label: React.ReactNode; onClick?: () => void }) =>
    onClick ? <button onClick={onClick}>{label}</button> : <span>{label}</span>,
}));
// The row and its menu: the project rail hands each row the project it is in, which its menu and link use.
vi.mock('../chat-section-element', () => ({
  ChatSectionElement: ({ conversation, projectId }: { conversation: { title: string }; projectId?: string }) => (
    <span data-testid="row" data-project={projectId ?? ''}>
      {conversation.title}
    </span>
  ),
  ChatItemSkeleton: () => <i data-testid="skeleton" />,
  GeneratingTitleItem: ({ slotId }: { slotId: string }) => <span data-testid="pending">{slotId}</span>,
}));
vi.mock('@/chat/project-api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/project-api')>()),
  ProjectApi: { get: h.get, listConversations: h.listConversations },
}));
vi.mock('@/lib/api', async (importActual) => ({
  ...(await importActual<typeof import('@/lib/api')>()),
  apiClient: { post: h.post, get: vi.fn(), patch: vi.fn() },
}));

import { clearSessionCache } from '@/lib/api/session-cache';
import { ErrorType } from '@/lib/api/api-error';
import { chatSlots } from '@/config';
import { useChatStore } from '@/chat/store';
import { useUserStore } from '@/lib/store/user-store';
import type { ProjectConversationRow } from '@/chat/project-api';
import type { UserProfile } from '@/lib/store/user-store';
import { ProjectConversationsSidebar } from '../project-conversations-sidebar';
import { createChatShareAdapter } from '../../share-adapter';

const ME = 'u-me';
const OTHER = 'u-other';
const DAY = 24 * 60 * 60 * 1000;
// One time for every row a test does not date itself, so rows made a millisecond apart keep the order they are listed in.
const NOW = Date.now();

function row(id: string, over: Partial<ProjectConversationRow> = {}): ProjectConversationRow {
  return {
    _id: id,
    title: id,
    sessionType: 'chat',
    userId: ME,
    initiator: ME,
    isShared: false,
    isArchived: false,
    status: 'Complete',
    lastActivityAt: NOW,
    projectVisibility: 'private',
    createdAt: new Date().toISOString(),
    updatedAt: new Date().toISOString(),
    ...over,
  };
}

// Each test its own project: the rail keeps the last project's rows between renders.
let projectNo = 0;
let projectId = '';
const renderRail = () => render(<Theme><ProjectConversationsSidebar projectId={projectId} /></Theme>);

const sharedSection = () => screen.queryByRole('group', { name: 'chat.sharedChats' });
const yourSection = () => screen.queryByRole('group', { name: 'chat.yourChats' });
const titlesIn = (section: HTMLElement | null) =>
  section ? within(section).queryAllByTestId('row').map((el) => el.textContent) : [];

type Section = 'shared' | 'own';
type ListParams = { page: number; limit: number; section?: Section };

/** The server's rule for `section` (`ProjectConversationSection`). */
const serverSectionOf = (r: ProjectConversationRow): Section => {
  // Someone else's is listed only because this person can read it too, by name or through the project.
  return r.userId === ME && !r.isShared && r.projectVisibility !== 'project' ? 'own' : 'shared';
};

/** What the project list route answers for `rows`: one section's page of them, newest first, as the server pages. */
function pageOf(rows: ProjectConversationRow[], { page, limit, section }: ListParams) {
  const inSection = rows
    .filter((r) => !section || serverSectionOf(r) === section)
    .sort((a, b) => b.lastActivityAt - a.lastActivityAt);
  return {
    conversations: inSection.slice((page - 1) * limit, page * limit),
    pagination: { page, limit, totalCount: inSection.length, totalPages: Math.ceil(inSection.length / limit) },
  };
}

function listRows(rows: ProjectConversationRow[]) {
  h.listConversations.mockImplementation((_projectId: string, params: ListParams) =>
    Promise.resolve(pageOf(rows, params)),
  );
}

/** The list requests made, as `section:last page of ten it reads`: More asks from the top, so page 2 comes with page 1. */
const requests = () =>
  h.listConversations.mock.calls.map(([, { section, page, limit }]: [string, ListParams]) => `${section}:${page - 1 + limit / 10}`);

/** A slot for `convId`, as opening the chat in this tab leaves it. */
function openSlot(convId: string, over: Record<string, unknown> = {}): string {
  const store = useChatStore.getState();
  const slotId = store.createSlot(convId);
  store.updateSlot(slotId, { isInitialized: true, isOwner: true, isShared: false, projectVisibility: 'private', ...over });
  return slotId;
}

/** `count` of the viewer's private chats, newest first, all newer than `before`. */
const privateChats = (count: number, before = NOW) =>
  Array.from({ length: count }, (_, i) => row(`Mine ${i + 1}`, { lastActivityAt: before - i * 1000 }));

const more = (section: HTMLElement | null) => (section ? within(section).queryByRole('button', { name: 'common.more' }) : null);

beforeEach(() => {
  vi.clearAllMocks();
  clearSessionCache();
  useChatStore.getState().reset();
  useUserStore.setState({ profile: { userId: ME } as UserProfile });
  projectId = `p-sections-${++projectNo}`;
  h.get.mockResolvedValue({ _id: projectId, name: 'Launch plan', color: '#f00' });
});

afterEach(() => {
  cleanup();
  h.uid = ME;
});

describe('project rail sections', () => {
  it('files each chat under the section its sharing puts it in', async () => {
    listRows([
      row('Private notes'),
      row('Shared by me', { isShared: true }),
      row('Teammate open to project', { userId: OTHER, initiator: OTHER, projectVisibility: 'project' }),
      row('Mine open to project', { projectVisibility: 'project' }),
      row('Shared with me', { userId: OTHER, initiator: OTHER, isShared: true }),
      row('Teammate private', { userId: OTHER, initiator: OTHER }),
    ]);

    renderRail();

    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(6));
    // Everything someone else can read too, the viewer's own chat the project reads included.
    expect(titlesIn(sharedSection())).toEqual([
      'Shared by me',
      'Teammate open to project',
      'Mine open to project',
      'Shared with me',
      'Teammate private',
    ]);
    expect(titlesIn(yourSection())).toEqual(['Private notes']);
    // Two sections and no other, the chats others read first, as in the main rail.
    expect(screen.getAllByRole('group').map((el) => el.getAttribute('aria-label'))).toEqual(['chat.sharedChats', 'chat.yourChats']);
  });

  it('hides Group chats with no chat in it, but never Your chats', async () => {
    listRows([row('Private notes')]);
    const { unmount } = renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(1));
    expect(yourSection()).not.toBeNull();
    expect(sharedSection()).toBeNull();
    expect(screen.queryByText('chat.sharedChats')).toBeNull();
    unmount();

    projectId = `p-sections-${++projectNo}`;
    listRows([row('Shared by me', { isShared: true })]);
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(1));
    expect(sharedSection()).not.toBeNull();
    // Your chats always shows, as in the main rail: empty, it says so, and its + still starts a chat.
    expect(within(yourSection()!).getByText('chat.yourChatsEmpty')).toBeTruthy();
  });

  it('with a way to start one, keeps an empty Group chats with its + and the short line it is given', async () => {
    const before = chatSlots.useSharedChatsStart;
    chatSlots.useSharedChatsStart = () => ({ onAdd: () => {}, addLabel: 'Start one', emptyText: 'Started ones show here' });
    try {
      listRows([row('Private notes')]);
      renderRail();
      await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(1));
      const add = within(sharedSection()!).getByRole('button', { name: 'Start one' });
      const heading = within(sharedSection()!).getByText('chat.sharedChats').parentElement as HTMLElement;
      expect(heading.contains(add)).toBe(true);
      expect(sharedSection()!.textContent).toBe(`${heading.textContent}Started ones show here`);
    } finally {
      chatSlots.useSharedChatsStart = before;
    }
  });

  it('moves a chat when people are added or removed, without a reload', async () => {
    listRows([row('Plan'), row('Other private')]);
    const slotId = openSlot('Plan');
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Plan', 'Other private']));
    expect(sharedSection()).toBeNull();
    const loads = h.listConversations.mock.calls.length;

    // What the share answer writes on the open chat's slot.
    act(() => useChatStore.getState().updateSlot(slotId, { isShared: true }));
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Plan']));
    expect(titlesIn(yourSection())).toEqual(['Other private']);

    act(() => useChatStore.getState().updateSlot(slotId, { isShared: false }));
    await waitFor(() => expect(sharedSection()).toBeNull());
    expect(titlesIn(yourSection())).toEqual(['Plan', 'Other private']);
    expect(h.listConversations.mock.calls.length).toBe(loads);
  });

  it('moves a chat when it becomes readable by the project, without a reload', async () => {
    listRows([row('Plan'), row('Other private')]);
    const slotId = openSlot('Plan');
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Plan', 'Other private']));
    const loads = h.listConversations.mock.calls.length;

    act(() => useChatStore.getState().updateSlot(slotId, { projectVisibility: 'project' }));
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Plan']));
    expect(titlesIn(yourSection())).toEqual(['Other private']);

    // Someone added to it, then the project's reading ended: others still read it, so it stays.
    act(() => useChatStore.getState().updateSlot(slotId, { isShared: true }));
    act(() => useChatStore.getState().updateSlot(slotId, { projectVisibility: 'private' }));
    expect(titlesIn(sharedSection())).toEqual(['Plan']);

    // The last of them taken out: the viewer's alone again.
    act(() => useChatStore.getState().updateSlot(slotId, { isShared: false }));
    await waitFor(() => expect(sharedSection()).toBeNull());
    expect(titlesIn(yourSection())).toEqual(['Plan', 'Other private']);
    expect(h.listConversations.mock.calls.length).toBe(loads);
  });

  it('keeps date groups inside each section', async () => {
    const old = Date.now() - 40 * DAY;
    listRows([
      row('Shared today', { isShared: true }),
      row('Shared long ago', { isShared: true, lastActivityAt: old }),
      row('Mine today'),
      row('Mine long ago', { lastActivityAt: old }),
    ]);
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(4));

    for (const section of [sharedSection(), yourSection()]) {
      expect(section).not.toBeNull();
      expect(within(section!).getByText('timeGroup.today')).toBeTruthy();
      expect(within(section!).getByText('timeGroup.older')).toBeTruthy();
    }
    expect(titlesIn(sharedSection())).toEqual(['Shared today', 'Shared long ago']);
    expect(titlesIn(yourSection())).toEqual(['Mine today', 'Mine long ago']);
  });

  it('gives rows in both sections the project row and its menu', async () => {
    listRows([row('Shared by me', { isShared: true }), row('Private notes')]);
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(2));

    expect(titlesIn(sharedSection())).toEqual(['Shared by me']);
    expect(titlesIn(yourSection())).toEqual(['Private notes']);
    for (const el of screen.getAllByTestId('row')) expect(el.getAttribute('data-project')).toBe(projectId);
  });

  it("keeps someone else's chat in the shared section while it is open here", async () => {
    listRows([row('Teammate private', { userId: OTHER, initiator: OTHER }), row('Mine')]);
    // Their chat, open here: its slot knows it is shared with nobody and private to the project.
    openSlot('Teammate private', { isOwner: false });
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(2));
    expect(titlesIn(sharedSection())).toEqual(['Teammate private']);
    expect(titlesIn(yourSection())).toEqual(['Mine']);
  });

  it('keeps an open shared agent chat in the shared section', async () => {
    listRows([row('Agent shared', { sessionType: 'agent', agentKey: 'ag-1', isShared: true }), row('Mine')]);
    // The chat page writes `isShared: false` on every agent chat's slot: it says "can be continued privately".
    openSlot('Agent shared', { threadAgentId: 'ag-1', isShared: false });
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(2));
    expect(useChatStore.getState().slots[Object.keys(useChatStore.getState().slots)[0]].isShared).toBe(false);
    expect(titlesIn(sharedSection())).toEqual(['Agent shared']);
    expect(titlesIn(yourSection())).toEqual(['Mine']);
  });

  it('files no chat until the viewer is known, and shows the skeleton meanwhile', async () => {
    useUserStore.setState({ profile: null });
    listRows([row('Private notes'), row('Shared by me', { isShared: true })]);
    renderRail();
    await waitFor(() => expect(h.listConversations).toHaveBeenCalledTimes(2));
    await act(async () => {});

    expect(screen.queryAllByTestId('row')).toHaveLength(0);
    expect(sharedSection()).toBeNull();
    expect(screen.getAllByTestId('skeleton').length).toBeGreaterThan(0);

    act(() => useUserStore.setState({ profile: { userId: ME } as UserProfile }));
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Private notes']));
    expect(titlesIn(sharedSection())).toEqual(['Shared by me']);
    expect(screen.queryByTestId('skeleton')).toBeNull();
  });

  it('moves a chat back to Your chats when the project can no longer read it', async () => {
    listRows([row('Plan', { projectVisibility: 'project' }), row('Other')]);
    const slotId = openSlot('Plan', { projectVisibility: 'project' });
    renderRail();
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Plan']));
    const loads = h.listConversations.mock.calls.length;

    act(() => useChatStore.getState().updateSlot(slotId, { projectVisibility: 'private' }));
    await waitFor(() => expect(sharedSection()).toBeNull());
    expect(titlesIn(yourSection())).toEqual(['Plan', 'Other']);
    expect(h.listConversations.mock.calls.length).toBe(loads);
  });

  it('leaves a chat where the list put it while its slot knows nothing of its sharing', async () => {
    listRows([row('Plan', { projectVisibility: 'project' })]);
    openSlot('Plan', { projectVisibility: null, isShared: undefined });
    renderRail();
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Plan']));
    expect(titlesIn(yourSection())).toEqual([]);
  });

  it('shows a chat once when two of its slots disagree', async () => {
    listRows([row('Plan')]);
    openSlot('Plan', { isShared: true });
    openSlot('Plan', { isShared: false });
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(1));
    expect(titlesIn(sharedSection()).length + titlesIn(yourSection()).length).toBe(1);
  });

  it('moves a chat both ways through the share panel, with no list request', async () => {
    listRows([row('Plan'), row('Other')]);
    openSlot('Plan');
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Plan', 'Other']));
    const loads = h.listConversations.mock.calls.length;
    const adapter = createChatShareAdapter('Plan');

    h.post.mockResolvedValueOnce({ data: { isShared: true, sharedWith: [{ userId: OTHER, accessLevel: 'read' }] } });
    await act(async () => adapter.share({ userIds: [OTHER], role: 'READER' } as never));
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Plan']));

    h.post.mockResolvedValueOnce({ data: { isShared: false, sharedWith: [] } });
    await act(async () => adapter.removeMember(OTHER));
    await waitFor(() => expect(sharedSection()).toBeNull());
    expect(titlesIn(yourSection())).toEqual(['Plan', 'Other']);
    expect(h.listConversations.mock.calls.length).toBe(loads);
    expect(h.post).toHaveBeenCalledTimes(2);
  });

  it('moves a chat on a share answer that carries no list of people', async () => {
    listRows([row('Plan')]);
    openSlot('Plan');
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Plan']));
    h.post.mockResolvedValueOnce({ data: {} });
    await act(async () => createChatShareAdapter('Plan').share({ userIds: [OTHER], role: 'READER' } as never));
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Plan']));
  });

  it('puts a chat still being written in Your chats, which shows for it alone', async () => {
    listRows([row('Shared', { isShared: true })]);
    const store = useChatStore.getState();
    const slotId = store.createSlot(null);
    store.updateSlot(slotId, { projectId, isStreaming: true } as never);
    store.addPendingConversation(slotId);
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(1));
    expect(titlesIn(sharedSection())).toEqual(['Shared']);
    expect(within(yourSection()!).getAllByTestId('pending')).toHaveLength(1);
    expect(within(sharedSection()!).queryAllByTestId('pending')).toHaveLength(0);
  });

  it.each([
    ['nothing asked, a project that shares its new chats', { chatSharing: 'members' }, {}, 'chat.sharedChats'],
    ['nothing asked, a project that keeps them private', { chatSharing: 'private' }, {}, 'chat.yourChats'],
    ['"Only you" asked in a project that shares them', { chatSharing: 'members' }, { projectVisibility: 'private' }, 'chat.yourChats'],
    ['the project asked for in one that keeps them private', { chatSharing: 'private' }, { projectVisibility: 'project' }, 'chat.sharedChats'],
    ['someone added while its first answer streams', { chatSharing: 'members' }, { isShared: true }, 'chat.sharedChats'],
  ])('puts a chat still being written where its row will be: %s', async (_case, setting, slot, heading) => {
    h.get.mockResolvedValue({ _id: projectId, name: 'Launch plan', color: '#f00', ...setting });
    listRows([]);
    const store = useChatStore.getState();
    const slotId = store.createSlot(null);
    store.updateSlot(slotId, { projectId, isStreaming: true, ...slot } as never);
    store.addPendingConversation(slotId);
    renderRail();
    const pending = await screen.findByTestId('pending');
    expect(pending.closest('[role="group"]')?.getAttribute('aria-label')).toBe(heading);
  });

  it('shows only Your chats, empty, when the project has no chats', async () => {
    listRows([]);
    renderRail();
    await waitFor(() => expect(screen.getByText('chat.yourChatsEmpty')).toBeTruthy());
    expect(sharedSection()).toBeNull();
    expect(within(yourSection()!).getByText('chat.yourChatsEmpty')).toBeTruthy();
    expect(screen.queryByText('common.more')).toBeNull();
  });

  it("starts a chat only the viewer can see from Your chats' +; New chat above it follows the project's setting", async () => {
    listRows([row('Plan')]);
    openSlot('Plan');
    window.history.replaceState(null, '', `/chat/?projectId=${projectId}&conversationId=Plan`);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Plan']));

    fireEvent.click(within(yourSection()!).getByRole('button', { name: 'chat.projects.newOnlyYouChat' }));

    expect(window.location.search).toBe(`?projectId=${projectId}&onlyMe=1`);
    expect(useChatStore.getState().activeSlotId).toBeNull();
    expect(useChatStore.getState().onlyMeChatIn).toBe(projectId);

    fireEvent.click(screen.getByText('chat.projects.newChatInProject'));
    expect(window.location.search).toBe(`?projectId=${projectId}`);
    expect(useChatStore.getState().onlyMeChatIn).toBeNull();
  });
});

describe('each section lists its own pages', () => {
  it('asks for the first page of each section on its own', async () => {
    listRows([row('Shared', { isShared: true }), row('Mine')]);
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(2));

    expect(requests().sort()).toEqual(['own:1', 'shared:1']);
    for (const [pid, params] of h.listConversations.mock.calls) {
      expect(pid).toBe(projectId);
      expect(params).toMatchObject({ page: 1, limit: 10 });
    }
  });

  it('shows the shared section when ten newer private chats would fill a page', async () => {
    const now = Date.now();
    listRows([
      ...privateChats(10, now),
      row('Older shared', { isShared: true, lastActivityAt: now - DAY }),
      row('Older teammate chat', { userId: OTHER, initiator: OTHER, lastActivityAt: now - 2 * DAY }),
    ]);
    renderRail();

    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Older shared', 'Older teammate chat']));
    expect(titlesIn(yourSection())).toHaveLength(10);
  });

  it('shows Your chats when ten newer shared chats would fill a page', async () => {
    const now = Date.now();
    listRows([
      ...Array.from({ length: 10 }, (_, i) => row(`Shared ${i + 1}`, { isShared: true, lastActivityAt: now - i * 1000 })),
      row('Older private', { lastActivityAt: now - DAY }),
    ]);
    renderRail();

    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Older private']));
    expect(titlesIn(sharedSection())).toHaveLength(10);
  });

  it('gives a section with more chats a More that loads its next page, and only its own', async () => {
    listRows([...privateChats(13), row('Shared', { isShared: true })]);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    expect(more(sharedSection())).toBeNull();
    expect(more(yourSection())).not.toBeNull();

    fireEvent.click(more(yourSection())!);

    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(13));
    expect(titlesIn(yourSection())).toEqual(privateChats(13).map((r) => r.title));
    expect(requests().filter((r) => r.startsWith('own')).sort()).toEqual(['own:1', 'own:2']);
    expect(requests().filter((r) => r.startsWith('shared'))).toEqual(['shared:1']);
    expect(h.listConversations.mock.calls.at(-1)?.[1]).toMatchObject({ section: 'own', page: 1, limit: 20 });
    expect(titlesIn(sharedSection())).toEqual(['Shared']);
    // The last page is in: no More.
    expect(more(yourSection())).toBeNull();
  });

  it("loads the shared section's next page into the shared section", async () => {
    const now = Date.now();
    const shared = Array.from({ length: 11 }, (_, i) =>
      row(`Shared ${i + 1}`, { isShared: true, lastActivityAt: now - i * 1000 }),
    );
    listRows([...shared, row('Mine')]);
    renderRail();
    await waitFor(() => expect(titlesIn(sharedSection())).toHaveLength(10));
    expect(more(yourSection())).toBeNull();

    fireEvent.click(more(sharedSection())!);

    await waitFor(() => expect(titlesIn(sharedSection())).toHaveLength(11));
    expect(titlesIn(sharedSection()).at(-1)).toBe('Shared 11');
    expect(titlesIn(yourSection())).toEqual(['Mine']);
    expect(more(sharedSection())).toBeNull();
  });

  it('asks for a next page once, however often More is clicked while it is on its way', async () => {
    const all = privateChats(25);
    listRows(all);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    let answer: (v: unknown) => void = () => {};
    h.listConversations.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));

    fireEvent.click(more(yourSection())!);
    fireEvent.click(more(yourSection())!);
    fireEvent.click(more(yourSection())!);
    await act(async () => answer(pageOf(all, { page: 1, limit: 20, section: 'own' })));

    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(20));
    expect(requests().filter((r) => r === 'own:2')).toHaveLength(1);
    expect(requests()).not.toContain('own:3');
    expect(more(yourSection())).not.toBeNull();
  });

  it('keeps the pages More opened when the list loads again', async () => {
    listRows([...privateChats(13), row('Shared', { isShared: true })]);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(13));
    const before = h.listConversations.mock.calls.length;

    // A chat elsewhere changed: the rail loads again.
    act(() => useChatStore.getState().bumpConversationsVersion());
    await waitFor(() => expect(h.listConversations.mock.calls.length).toBe(before + 2));

    const again = h.listConversations.mock.calls.slice(before).map(([, params]: [string, ListParams]) => params);
    expect(again).toEqual(
      expect.arrayContaining([
        expect.objectContaining({ section: 'own', page: 1, limit: 20 }),
        expect.objectContaining({ section: 'shared', page: 1, limit: 10 }),
      ]),
    );
    await act(async () => {});
    expect(titlesIn(yourSection())).toHaveLength(13);
    expect(more(yourSection())).toBeNull();
    expect(titlesIn(sharedSection())).toEqual(['Shared']);
  });

  it('drops a next page that lands after the list was loaded again', async () => {
    const all = privateChats(13);
    listRows(all);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    let answer: (v: unknown) => void = () => {};
    h.listConversations.mockImplementationOnce(() => new Promise((resolve) => (answer = resolve)));
    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(requests()).toContain('own:2'));

    // A chat elsewhere changed: the rail loads every first page again, and those land first.
    listRows(privateChats(12));
    act(() => useChatStore.getState().bumpConversationsVersion());
    await waitFor(() => expect(requests().filter((r) => r.endsWith(':1'))).toHaveLength(4));
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    await act(async () => answer(pageOf(all, { page: 1, limit: 20, section: 'own' })));

    expect(titlesIn(yourSection())).toHaveLength(10);
    expect(more(yourSection())).not.toBeNull();
  });

  it('shows a chat that came in since page 1 was read, and each chat once', async () => {
    const all = privateChats(13);
    listRows(all);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    // A new chat at the top shifts every chat one place down.
    listRows([row('Mine 0', { lastActivityAt: NOW + 1000 }), ...all]);

    fireEvent.click(more(yourSection())!);

    await waitFor(() => expect(requests()).toContain('own:2'));
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Mine 0', ...all.map((r) => r.title)]));
  });

  it('skips no chat when one it showed was deleted since', async () => {
    const all = privateChats(25);
    listRows(all);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    // Deleted elsewhere: the eleventh chat is now on page 1, which is read already.
    const left = all.filter((_, i) => i !== 2);
    listRows(left);

    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(left.slice(0, 20).map((r) => r.title)));
    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(left.map((r) => r.title)));
  });

  it('shows a chat in both lists once, in the shared section', async () => {
    // Shared after Your chats was read, or unshared after the shared section was: each list names it.
    const plan = row('Plan', { isShared: true });
    h.listConversations.mockImplementation((_projectId: string, params: ListParams) =>
      Promise.resolve(
        pageOf(params.section === 'shared' ? [plan] : [{ ...plan, isShared: false }, row('Mine', { lastActivityAt: NOW - 1000 })], params),
      ),
    );
    renderRail();

    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Mine']));
    expect(titlesIn(sharedSection())).toEqual(['Plan']);
    expect(screen.getAllByTestId('row').map((el) => el.textContent)).toEqual(['Plan', 'Mine']);
  });

  it('keeps More after a reload of the pages it opened while the section has more', async () => {
    const all = privateChats(25);
    listRows(all);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(20));
    const before = h.listConversations.mock.calls.length;

    // The reload reads both opened pages as one page of 20: its page count is the server's for 20, not for 10.
    act(() => useChatStore.getState().bumpConversationsVersion());
    await waitFor(() => expect(h.listConversations.mock.calls.length).toBe(before + 2));
    expect(h.listConversations.mock.calls.slice(before).map(([, params]: [string, ListParams]) => params)).toContainEqual(
      expect.objectContaining({ section: 'own', page: 1, limit: 20 }),
    );
    await act(async () => {});
    expect(titlesIn(yourSection())).toHaveLength(20);
    expect(more(yourSection())).not.toBeNull();

    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(25));
    expect(h.listConversations.mock.calls.at(-1)?.[1]).toMatchObject({ section: 'own', page: 1, limit: 30 });
    expect(more(yourSection())).toBeNull();
  });

  it('asks a reload for at most the 100 chats the route gives at once, however many pages More opened', async () => {
    const all = privateChats(115);
    // As the route does: a page of more than 100 is refused.
    h.listConversations.mockImplementation((_projectId: string, params: ListParams) =>
      params.limit > 100 ? Promise.reject(new Error('400')) : Promise.resolve(pageOf(all, params)),
    );
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    for (let shown = 20; shown <= 110; shown += 10) {
      fireEvent.click(more(yourSection())!);
      await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(Math.min(shown, 115)));
    }
    expect(requests()).toContain('own:11');
    const before = h.listConversations.mock.calls.length;

    act(() => useChatStore.getState().bumpConversationsVersion());
    await waitFor(() => expect(h.listConversations.mock.calls.length).toBe(before + 2));
    const own = h.listConversations.mock.calls.slice(before).map(([, params]: [string, ListParams]) => params).find((p) => p.section === 'own');
    expect(own).toMatchObject({ page: 1, limit: 100 });
    // The reload answered: ten pages shown, with More for the rest.
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(100));
    expect(more(yourSection())).not.toBeNull();
  });

  it('asks for a next page again after one that failed', async () => {
    listRows(privateChats(13));
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    h.listConversations.mockImplementationOnce(() => Promise.reject(new Error('offline')));

    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(requests().filter((r) => r === 'own:2')).toHaveLength(1));
    await act(async () => {});
    expect(titlesIn(yourSection())).toHaveLength(10);

    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(13));
    expect(requests().filter((r) => r === 'own:2')).toHaveLength(2);
  });

  it.each([403, 404] as const)('says the project is gone when a next page answers %i, as a reload would', async (statusCode) => {
    listRows(privateChats(13));
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    h.listConversations.mockImplementationOnce(() =>
      Promise.reject({ type: statusCode === 404 ? ErrorType.NOT_FOUND : ErrorType.AUTHORIZATION_ERROR, message: 'no', statusCode }),
    );

    fireEvent.click(more(yourSection())!);

    expect(await screen.findByText('chat.projects.unavailable')).toBeTruthy();
    expect(titlesIn(yourSection())).toEqual([]);
    expect(more(yourSection())).toBeNull();
  });

  it('keeps the project gone when a reload asked before More\'s 403 lands after it', async () => {
    const rows = privateChats(13);
    listRows(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    // A reload goes out and is held; then More is refused.
    const held: Array<() => void> = [];
    h.listConversations.mockImplementation((_projectId: string, params: ListParams) =>
      params.limit === 10
        ? new Promise((resolve) => held.push(() => resolve(pageOf(rows, params))))
        : Promise.reject({ type: ErrorType.AUTHORIZATION_ERROR, message: 'no', statusCode: 403 }),
    );
    act(() => useChatStore.getState().bumpConversationsVersion());
    await waitFor(() => expect(held).toHaveLength(2));

    fireEvent.click(more(yourSection())!);
    expect(await screen.findByText('chat.projects.unavailable')).toBeTruthy();

    await act(async () => held.forEach((answer) => answer()));
    expect(screen.queryByText('chat.projects.unavailable')).not.toBeNull();
    expect(titlesIn(yourSection())).toEqual([]);
  });

  it('keeps a section with a next page, and its More, when every chat it shows moved out', async () => {
    const now = Date.now();
    // Eleven of my chats shared with people: page 1 holds ten, and each is open here, unshared since it loaded.
    const shared = Array.from({ length: 11 }, (_, i) => row(`Shared ${i + 1}`, { isShared: true, lastActivityAt: now - i * 1000 }));
    listRows(shared);
    shared.slice(0, 10).forEach((r) => openSlot(r._id));
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(10));
    expect(titlesIn(sharedSection())).toEqual([]);
    expect(more(sharedSection())).not.toBeNull();

    fireEvent.click(more(sharedSection())!);

    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Shared 11']));
    expect(h.listConversations.mock.calls.at(-1)?.[1]).toMatchObject({ section: 'shared', page: 1, limit: 20 });
  });
});


describe('sections of a project shown again', () => {
  it('come from the cache with no request, with a sharing change made meanwhile applied', async () => {
    listRows([row('Plan'), row('Shared', { isShared: true })]);
    const slotId = openSlot('Plan');
    const first = renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Plan']));
    first.unmount();
    const loads = h.listConversations.mock.calls.length;

    act(() => useChatStore.getState().updateSlot(slotId, { isShared: true }));
    renderRail();

    expect(titlesIn(sharedSection())).toEqual(['Shared', 'Plan']);
    expect(titlesIn(yourSection())).toEqual([]);
    expect(h.listConversations.mock.calls.length).toBe(loads);
  });

  it("never show the last project's rows in either section under the next project", async () => {
    listRows([row('A private'), row('A shared', { isShared: true })]);
    const view = renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(2));
    const answers: Array<() => void> = [];
    const next = [row('B shared', { isShared: true })];
    h.listConversations.mockImplementation(
      (_p: string, params: ListParams) => new Promise((resolve) => answers.push(() => resolve(pageOf(next, params)))),
    );

    view.rerender(<Theme><ProjectConversationsSidebar projectId={`${projectId}-b`} /></Theme>);

    expect(screen.queryAllByTestId('row')).toHaveLength(0);
    expect(sharedSection()).toBeNull();
    expect(yourSection()).toBeNull();
    await waitFor(() => expect(answers).toHaveLength(2));
    await act(async () => answers.forEach((answer) => answer()));
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['B shared']));
    expect(titlesIn(yourSection())).toEqual([]);
  });

  it('never show the rows of a load that was out for the person signed in before', async () => {
    const out: Array<{ params: ListParams; resolve: (page: unknown) => void }> = [];
    h.listConversations.mockImplementation(
      (_p: string, params: ListParams) => new Promise((resolve) => out.push({ params, resolve })),
    );
    renderRail();
    await waitFor(() => expect(out).toHaveLength(2));
    const firstPersonsLoads = out.slice();

    // Someone else signs in while the first person's sections are on their way.
    h.uid = 'u-next';
    act(() => useUserStore.setState({ profile: { userId: 'u-next' } as UserProfile }));
    await act(async () => firstPersonsLoads.forEach((load) => load.resolve(pageOf(privateChats(3), load.params))));
    for (let i = 0; i < 4; i++) await act(async () => new Promise((resolve) => setTimeout(resolve, 0)));

    // The scenario happened: the first person's sections were answered, with their private chats.
    expect(firstPersonsLoads.map((load) => load.params.section).sort()).toEqual(['own', 'shared']);
    // Then: none of those rows is drawn for the person signed in now.
    expect(screen.queryAllByTestId('row').map((el) => el.textContent)).toEqual([]);
  });
});
