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
  search: '',
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/chat',
  useSearchParams: () => new URLSearchParams(h.search),
}));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: h.t, i18n: { language: 'en-US' } }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/chat-star-icon', () => ({ ChatStarIcon: () => null }));
// The rail and, beside it, the More chats panel a section's More opens.
vi.mock('@/app/components/sidebar', () => ({
  SidebarBase: ({ children, secondaryPanel }: { children: React.ReactNode; secondaryPanel?: React.ReactNode }) => (
    <div>
      {children}
      {secondaryPanel}
    </div>
  ),
  SecondaryPanel: ({ header, children }: { header: React.ReactNode; children: React.ReactNode }) => (
    <section data-testid="more-panel">
      {header}
      {children}
    </section>
  ),
  SidebarBackHeader: ({ title, onBack }: { title: string; onBack: () => void }) => (
    <button onClick={onBack} data-testid="more-panel-back">
      {title}
    </button>
  ),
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
  SidebarItem: ({ label, onClick, rightSlot }: { label: React.ReactNode; onClick?: () => void; rightSlot?: React.ReactNode }) =>
    onClick ? (
      <span>
        <button onClick={onClick}>{label}</button>
        {rightSlot}
      </span>
    ) : (
      <span>{label}</span>
    ),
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
  StartChatButton: () => null,
  // The mark a More carries for the chats it hides.
  ChatDotMark: ({ dot }: { dot: string }) => <i data-testid="more-mark" data-dot={dot} />,
  markWords: (_t: unknown, mark: { dot: string }) => mark.dot,
}));
vi.mock('@/chat/project-api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/project-api')>()),
  ProjectApi: { get: h.get, listConversations: h.listConversations },
}));
vi.mock('@/lib/api', async (importActual) => ({
  ...(await importActual<typeof import('@/lib/api')>()),
  apiClient: { post: h.post, get: vi.fn(), patch: vi.fn() },
}));

import { isGoneError } from '@/lib/api/api-error';
import { clearSessionCache } from '@/lib/api/session-cache';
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
const panel = () => screen.queryByTestId('more-panel');
/** `count` chats shared with people, newest first, all newer than `before`. */
const sharedChats = (count: number, before = NOW) =>
  Array.from({ length: count }, (_, i) => row(`Shared ${i + 1}`, { isShared: true, lastActivityAt: before - i * 1000 }));

beforeEach(() => {
  h.search = '';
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

    // Everything someone else can read too, the viewer's own chat the project reads included: the first three show,
    // as in the main rail, and More has the rest.
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Shared by me', 'Teammate open to project', 'Mine open to project']));
    expect(titlesIn(yourSection())).toEqual(['Private notes']);
    // Two sections and no other, the chats others read first, as in the main rail.
    expect(screen.getAllByRole('group').map((el) => el.getAttribute('aria-label'))).toEqual(['chat.sharedChats', 'chat.yourChats']);

    fireEvent.click(more(sharedSection())!);
    await waitFor(() =>
      expect(titlesIn(panel())).toEqual([
        'Shared by me',
        'Teammate open to project',
        'Mine open to project',
        'Shared with me',
        'Teammate private',
      ]),
    );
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

  it('files Your chats under the day of their last activity and lists Group chats as one, as the main rail does', async () => {
    const old = Date.now() - 40 * DAY;
    listRows([
      row('Shared today', { isShared: true }),
      row('Shared long ago', { isShared: true, lastActivityAt: old }),
      row('Mine today'),
      row('Mine long ago', { lastActivityAt: old }),
    ]);
    renderRail();
    await waitFor(() => expect(screen.getAllByTestId('row')).toHaveLength(4));

    expect(within(yourSection()!).getByText('timeGroup.today')).toBeTruthy();
    expect(within(yourSection()!).getByText('timeGroup.older')).toBeTruthy();
    expect(within(sharedSection()!).queryByText('timeGroup.today')).toBeNull();
    expect(within(sharedSection()!).queryByText('timeGroup.older')).toBeNull();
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

describe('each section shows its first chats, then More, as the main rail does', () => {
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
    expect(titlesIn(yourSection())).toEqual(privateChats(5, now).map((r) => r.title));
  });

  it('shows Your chats when ten newer shared chats would fill a page', async () => {
    const now = Date.now();
    listRows([...sharedChats(10, now), row('Older private', { lastActivityAt: now - DAY })]);
    renderRail();

    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Older private']));
    expect(titlesIn(sharedSection())).toEqual(['Shared 1', 'Shared 2', 'Shared 3']);
  });

  it('shows the first three group chats and the first five of your chats, each with a More for the rest', async () => {
    listRows([...privateChats(7), ...sharedChats(4)]);
    renderRail();

    await waitFor(() => expect(titlesIn(yourSection())).toEqual(privateChats(5).map((r) => r.title)));
    expect(titlesIn(sharedSection())).toEqual(['Shared 1', 'Shared 2', 'Shared 3']);
    expect(more(sharedSection())).not.toBeNull();
    expect(more(yourSection())).not.toBeNull();
    // One page of each section is all the rail reads, whatever it holds.
    expect(requests().sort()).toEqual(['own:1', 'shared:1']);
  });

  it('keeps the row of the open chat when others move up past it, and More for the rest', async () => {
    listRows([...privateChats(7), ...sharedChats(6)]);
    h.search = 'conversationId=Shared 5';
    renderRail();

    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Shared 1', 'Shared 2', 'Shared 3', 'Shared 5']));
    expect(titlesIn(yourSection())).toEqual(privateChats(5).map((r) => r.title));
    expect(more(sharedSection())).not.toBeNull();
  });

  it('gives no More to a section whose chats all show', async () => {
    listRows([...privateChats(5), ...sharedChats(3)]);
    renderRail();

    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(5));
    expect(titlesIn(sharedSection())).toHaveLength(3);
    expect(more(yourSection())).toBeNull();
    expect(more(sharedSection())).toBeNull();
  });

  it("opens all of Your chats in the project beside the rail, read from the project's list, and closes on a second More", async () => {
    const mine = privateChats(7);
    listRows([...mine, ...sharedChats(4)]);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(5));
    const railLoads = h.listConversations.mock.calls.length;

    fireEvent.click(more(yourSection())!);

    expect(useChatStore.getState()).toMatchObject({
      isMoreChatsPanelOpen: true,
      moreChatsSectionType: 'your',
      moreChatsProjectId: projectId,
    });
    await waitFor(() => expect(titlesIn(panel())).toEqual(mine.map((r) => r.title)));
    // The panel's own request, of the project's own section: the rail reads nothing more.
    expect(h.listConversations.mock.calls.slice(railLoads)).toEqual([[projectId, { page: 1, limit: 20, section: 'own' }, { suppressErrorToast: isGoneError }]]);
    expect(titlesIn(yourSection())).toHaveLength(5);
    // Its rows are the project's rows, and the project's list has no search to offer.
    for (const el of within(panel()!).getAllByTestId('row')) expect(el.getAttribute('data-project')).toBe(projectId);
    expect(within(panel()!).queryByRole('textbox')).toBeNull();

    fireEvent.click(more(yourSection())!);
    expect(panel()).toBeNull();
    expect(useChatStore.getState().moreChatsProjectId).toBeNull();
  });

  it("opens the shared section's own list from its More, in place of Your chats'", async () => {
    listRows([...privateChats(7), ...sharedChats(4)]);
    renderRail();
    await waitFor(() => expect(titlesIn(sharedSection())).toHaveLength(3));
    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(titlesIn(panel())).toHaveLength(7));

    fireEvent.click(more(sharedSection())!);

    await waitFor(() => expect(titlesIn(panel())).toEqual(sharedChats(4).map((r) => r.title)));
    expect(h.listConversations.mock.calls.at(-1)).toEqual([projectId, { page: 1, limit: 20, section: 'shared' }, { suppressErrorToast: isGoneError }]);
    expect(useChatStore.getState().moreChatsSectionType).toBe('shared');
  });

  it('closes the panel from its back arrow, and with the rail', async () => {
    listRows(privateChats(7));
    const view = renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(5));
    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(panel()).not.toBeNull());

    fireEvent.click(screen.getByTestId('more-panel-back'));
    expect(panel()).toBeNull();

    fireEvent.click(more(yourSection())!);
    await waitFor(() => expect(panel()).not.toBeNull());
    view.unmount();
    expect(useChatStore.getState()).toMatchObject({ isMoreChatsPanelOpen: false, moreChatsProjectId: null });
  });

  it('draws no panel the main rail opened, nor one opened for another project', async () => {
    listRows(privateChats(7));
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(5));

    act(() => useChatStore.getState().toggleMoreChatsPanel('your'));
    expect(panel()).toBeNull();
    act(() => useChatStore.getState().toggleMoreChatsPanel('your', `${projectId}-other`));
    expect(panel()).toBeNull();
    act(() => useChatStore.getState().toggleMoreChatsPanel('your', projectId));
    expect(panel()).not.toBeNull();
  });

  it('marks More with the strongest mark of the chats it hides, and leaves it plain when they have none', async () => {
    listRows([...privateChats(7), ...sharedChats(4)]);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(5));
    expect(within(yourSection()!).queryByTestId('more-mark')).toBeNull();
    expect(within(sharedSection()!).queryByTestId('more-mark')).toBeNull();

    // An answer in the seventh of my chats, the second it hides, finished out of view.
    act(() => useChatStore.setState({ unreadConversationIds: new Set(['Mine 7']) }));

    await waitFor(() => expect(within(yourSection()!).getByTestId('more-mark').getAttribute('data-dot')).toBe('finished'));
    expect(within(sharedSection()!).queryByTestId('more-mark')).toBeNull();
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

  it('keeps a section with a next page, and its More, when every chat it shows moved out', async () => {
    const now = Date.now();
    // Eleven of my chats shared with people: page 1 holds ten, and each is open here, unshared since it loaded.
    const shared = sharedChats(11, now);
    listRows(shared);
    shared.slice(0, 10).forEach((r) => openSlot(r._id));
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(5));
    expect(titlesIn(sharedSection())).toEqual([]);
    expect(more(sharedSection())).not.toBeNull();

    fireEvent.click(more(sharedSection())!);

    // The server's shared section, as it stands: the panel lists what the route says, and the rail keeps its refiling.
    await waitFor(() => expect(titlesIn(panel())).toHaveLength(11));
    expect(h.listConversations.mock.calls.at(-1)).toEqual([projectId, { page: 1, limit: 20, section: 'shared' }, { suppressErrorToast: isGoneError }]);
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
