import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor, within } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';


const h = vi.hoisted(() => ({
  t: (key: string) => key,
  get: vi.fn(),
  listConversations: vi.fn(),
  // The notification socket's handlers, by event, as the rail registers them.
  handlers: new Map<string, Set<(payload: unknown) => void>>(),
  socketListeners: new Set<(socket: unknown) => void>(),
}));

/** A stand-in for the notification socket: `on`/`off` keep the handlers, `serverSends` calls them. */
const fakeSocket = {
  connected: true,
  on: (event: string, handler: (payload: unknown) => void) => {
    if (!h.handlers.has(event)) h.handlers.set(event, new Set());
    h.handlers.get(event)!.add(handler);
  },
  off: (event: string, handler: (payload: unknown) => void) => {
    h.handlers.get(event)?.delete(handler);
  },
};

vi.mock('@/lib/socket/notification-socket', () => ({
  onNotificationSocket: (listener: (socket: unknown) => void) => {
    h.socketListeners.add(listener);
    // The socket there is when the rail starts listening: on a page just opened, often not yet connected.
    listener(fakeSocket);
    return () => h.socketListeners.delete(listener);
  },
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
vi.mock('@/chat/utils/current-user-id', () => ({ getCurrentUserId: () => 'u-me' }));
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
  apiClient: { post: vi.fn(), get: vi.fn(), patch: vi.fn() },
}));

import { clearSessionCache } from '@/lib/api/session-cache';
import { RAIL_UNPINNED_ROWS } from '@/chat/constants';
import { useChatStore } from '@/chat/store';
import { useUserStore } from '@/lib/store/user-store';
import type { ProjectConversationRow } from '@/chat/project-api';
import type { UserProfile } from '@/lib/store/user-store';
import {
  CHAT_SECTION_CHANGED_EVENT,
  SECTION_CHANGE_SETTLE_MS,
  ProjectConversationsSidebar,
} from '../project-conversations-sidebar';
import { FIRST_CONNECT_READ } from '../section-change-events';
import { pageOpens } from '@/lib/utils/page-opening';

/*
 * A chat of the shown project that is not open in this tab changes section elsewhere (the API, another tab, another
 * person): the server tells this person's tabs with `chatSectionChanged`, ids only, and the rail reads its sections
 * again, once per burst of events.
 */

const ME = 'u-me';
const NOW = Date.now();
/** How many of its chats Your chats shows before More, as in the main rail. */
const SHOWN = RAIL_UNPINNED_ROWS;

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

let projectNo = 0;
let projectId = '';
const renderRail = () => render(<Theme><ProjectConversationsSidebar projectId={projectId} /></Theme>);

const sharedSection = () => screen.queryByRole('group', { name: 'chat.sharedChats' });
const yourSection = () => screen.queryByRole('group', { name: 'chat.yourChats' });
const titlesIn = (section: HTMLElement | null) =>
  section ? within(section).queryAllByTestId('row').map((el) => el.textContent) : [];
const more = (section: HTMLElement | null) => (section ? within(section).queryByRole('button', { name: 'common.more' }) : null);

type Section = 'shared' | 'own';
type ListParams = { page: number; limit: number; section?: Section };

/** The server's rule for `section`, read from the rows as they are when the request comes. */
const serverSectionOf = (r: ProjectConversationRow): Section => {
  // Someone else's is listed only because this person can read it too, by name or through the project.
  return r.userId === ME && !r.isShared && r.projectVisibility !== 'project' ? 'own' : 'shared';
};

/** The server's rows: a test changes one in place, as a change made elsewhere does. */
function serve(rows: ProjectConversationRow[]) {
  h.listConversations.mockImplementation((_projectId: string, { page, limit, section }: ListParams) => {
    const inSection = rows
      .filter((r) => !section || serverSectionOf(r) === section)
      .sort((a, b) => b.lastActivityAt - a.lastActivityAt);
    return Promise.resolve({
      conversations: inSection.slice((page - 1) * limit, page * limit),
      pagination: { page, limit, totalCount: inSection.length, totalPages: Math.ceil(inSection.length / limit) },
    });
  });
}

/** The server sends `payload` to this person's sockets. */
const serverSends = (payload: unknown) =>
  act(() => {
    for (const handler of h.handlers.get(CHAT_SECTION_CHANGED_EVENT) ?? []) handler(payload);
  });

const listCalls = () => h.listConversations.mock.calls.length;

/** socket.io's own events on the socket: a drop, and the same socket connected again. */
const socketEmits = (event: 'connect' | 'disconnect') =>
  act(() => {
    for (const handler of h.handlers.get(event) ?? []) handler(undefined);
  });

/** This tab has `convId` open: its slot says what the tab last learnt of the chat's sharing. */
function openSlot(convId: string, over: Record<string, unknown> = {}) {
  const store = useChatStore.getState();
  const slotId = store.createSlot(convId);
  store.updateSlot(slotId, { isInitialized: true, isOwner: true, isShared: false, projectVisibility: 'private', ...over });
  return slotId;
}
const settle = () => act(() => new Promise((r) => setTimeout(r, SECTION_CHANGE_SETTLE_MS + 100)));

/** One more of the viewer's private chats than Your chats shows (it has More), and one shared chat. */
function world() {
  const mine = Array.from({ length: SHOWN + 1 }, (_, i) => row(`Mine ${i + 1}`, { lastActivityAt: NOW - i * 1000 }));
  return [...mine, row('Already shared', { isShared: true, lastActivityAt: NOW - 50_000 })];
}

beforeEach(() => {
  vi.clearAllMocks();
  fakeSocket.connected = true;
  // How long the read after a first connect waits is the main rail's test to check.
  FIRST_CONNECT_READ.spreadMs = 0;
  h.handlers.clear();
  h.socketListeners.clear();
  clearSessionCache();
  useChatStore.getState().reset();
  useUserStore.setState({ profile: { userId: ME } as UserProfile });
  projectId = `p-events-${++projectNo}`;
  h.get.mockResolvedValue({ _id: projectId, name: 'Launch plan', color: '#f00' });
});

afterEach(() => {
  cleanup();
});

describe('project rail: a chat changed section somewhere else', () => {
  it('moves a chat that is not open here to the shared section once the project can read it, and the sections\' totals follow', async () => {
    const rows = world();
    serve(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));
    expect(titlesIn(sharedSection())).toEqual(['Already shared']);
    // One past what Your chats shows: More.
    expect(more(yourSection())).not.toBeNull();
    const before = listCalls();

    // Made readable by the project in another tab (no slot here for it), and the server says so.
    rows[0]!.projectVisibility = 'project';
    await serverSends({ conversationId: 'Mine 1', projectId });

    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    expect(titlesIn(yourSection())).not.toContain('Mine 1');
    expect(titlesIn(yourSection())).toHaveLength(SHOWN);
    // As many of mine left as Your chats shows: no More.
    expect(more(yourSection())).toBeNull();
    // One read of each section's first page.
    expect(listCalls() - before).toBe(2);

    // Shared with nobody again and private: back under Your chats.
    rows[0]!.projectVisibility = 'private';
    await serverSends({ conversationId: 'Mine 1', projectId });
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Already shared']));
    expect(titlesIn(yourSection())).toContain('Mine 1');
    expect(more(yourSection())).not.toBeNull();
  });

  it('lists a chat just shared with the viewer', async () => {
    const rows = [row('Mine')];
    serve(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toEqual(['Mine']));
    expect(sharedSection()).toBeNull();

    rows.push(row('From a teammate', { userId: 'u-other', initiator: 'u-other', isShared: true }));
    await serverSends({ conversationId: 'From a teammate', projectId });
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['From a teammate']));
  });

  it("reads nothing for another project's chat, or for an event that names no chat", async () => {
    const rows = world();
    serve(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));
    const before = listCalls();

    rows[0]!.isShared = true;
    await serverSends({ conversationId: 'Mine 1', projectId: `${projectId}-other` });
    await serverSends({ projectId });
    await serverSends({ conversationId: '', projectId });
    await serverSends(null);
    await serverSends('chatSectionChanged');
    await settle();

    expect(listCalls()).toBe(before);
    expect(titlesIn(sharedSection())).toEqual(['Already shared']);
    expect(titlesIn(yourSection())).toContain('Mine 1');
  });

  it('reads the sections once for a burst of events', async () => {
    const rows = world();
    serve(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));
    const before = listCalls();

    rows[0]!.isShared = true;
    rows[1]!.projectVisibility = 'project';
    for (let i = 0; i < 6; i += 1) {
      await serverSends({ conversationId: i % 2 === 0 ? 'Mine 1' : 'Mine 2', projectId });
    }
    await settle();

    expect(listCalls() - before).toBe(2);
    expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Mine 2', 'Already shared']);
  });

  it('reads once more after a read that was already out when an event came, never more', async () => {
    const rows = world();
    serve(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));

    // The next read is slow: events land while it is out.
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    const served = h.listConversations.getMockImplementation()!;
    h.listConversations.mockImplementation(async (...args: Parameters<typeof served>) => {
      await gate;
      return served(...args);
    });
    const before = listCalls();
    await serverSends({ conversationId: 'Mine 1', projectId });
    await settle();
    expect(listCalls() - before).toBe(2);

    // Changed after that read began: it may have read the chat as it was.
    rows[0]!.isShared = true;
    await serverSends({ conversationId: 'Mine 1', projectId });
    await serverSends({ conversationId: 'Mine 1', projectId });
    await settle();
    expect(listCalls() - before).toBe(2);

    await act(async () => release());
    await waitFor(() => expect(listCalls() - before).toBe(4));
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    await settle();
    expect(listCalls() - before).toBe(4);
  });

  it('stops listening once the rail is gone', async () => {
    serve(world());
    const { unmount } = renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));
    expect(h.handlers.get(CHAT_SECTION_CHANGED_EVENT)?.size).toBe(1);
    unmount();
    expect(h.handlers.get(CHAT_SECTION_CHANGED_EVENT)?.size ?? 0).toBe(0);
    expect(h.socketListeners.size).toBe(0);
  });

  it('moves the chat open in this tab when it changed elsewhere: the read after the event wins over its older slot', async () => {
    const rows = world();
    serve(rows);
    const slotId = openSlot('Mine 1');
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toContain('Mine 1'));

    // Made readable by the project on the owner's phone; this tab's slot still says private.
    rows[0]!.projectVisibility = 'project';
    await serverSends({ conversationId: 'Mine 1', projectId });
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    expect(titlesIn(yourSection())).not.toContain('Mine 1');

    // It stays there: nothing that renders the rail again brings the older slot back.
    await settle();
    act(() => useChatStore.getState().updateSlot(slotId, { isOwner: true }));
    await settle();
    expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']);

    // Made private again here: the slot says what it said before, and the server's event for this change refiles it.
    act(() => useChatStore.getState().updateSlot(slotId, { projectVisibility: 'private' }));
    rows[0]!.projectVisibility = 'private';
    await serverSends({ conversationId: 'Mine 1', projectId });
    await waitFor(() => expect(titlesIn(yourSection())).toContain('Mine 1'));
    expect(titlesIn(sharedSection())).toEqual(['Already shared']);
  });

  it('keeps the chat where the read after the event put it when the rail is shown again from its cache', async () => {
    const rows = world();
    serve(rows);
    openSlot('Mine 1');
    const first = renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toContain('Mine 1'));
    rows[0]!.isShared = true;
    await serverSends({ conversationId: 'Mine 1', projectId });
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    first.unmount();

    const before = listCalls();
    renderRail();
    await settle();
    expect(listCalls(), 'shown from the cache').toBe(before);
    expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']);
    expect(titlesIn(yourSection())).not.toContain('Mine 1');
  });

  it('reads the sections once when the socket comes back after a drop, as it may have missed an event', async () => {
    const rows = world();
    serve(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));
    const before = listCalls();

    // Connected and never dropped: a connect alone reads nothing.
    await socketEmits('connect');
    await settle();
    expect(listCalls()).toBe(before);

    await socketEmits('disconnect');
    // Changed while the socket was down: the server kept no event for it.
    rows[0]!.isShared = true;
    await socketEmits('connect');
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    expect(listCalls() - before).toBe(2);

    // A burst of events around a reconnect reads once.
    await socketEmits('disconnect');
    await socketEmits('connect');
    await serverSends({ conversationId: 'Mine 2', projectId });
    await serverSends({ conversationId: 'Mine 3', projectId });
    await settle();
    expect(listCalls() - before).toBe(4);
  });

  it('stops listening for reconnects once the rail is gone', async () => {
    serve(world());
    const { unmount } = renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));
    expect(h.handlers.get('connect')?.size).toBe(1);
    expect(h.handlers.get('disconnect')?.size).toBe(1);
    unmount();
    expect(h.handlers.get('connect')?.size ?? 0).toBe(0);
    expect(h.handlers.get('disconnect')?.size ?? 0).toBe(0);
  });

  it('moves the chat open in this tab when it changed while the socket was down: the read after the reconnect wins over its older slot', async () => {
    const rows = world();
    serve(rows);
    const slotId = openSlot('Mine 1');
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toContain('Mine 1'));
    const before = listCalls();

    await socketEmits('disconnect');
    // Made readable by the project on the owner's phone; the event reached no socket of this tab.
    rows[0]!.projectVisibility = 'project';
    await socketEmits('connect');
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    expect(titlesIn(yourSection())).not.toContain('Mine 1');
    expect(listCalls() - before, 'one read of every section').toBe(2);

    // It stays there.
    act(() => useChatStore.getState().updateSlot(slotId, { isOwner: true }));
    await settle();
    expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']);
  });

  it('an event landing before the reconnect read starts still lets that read win over every older slot', async () => {
    const rows = world();
    serve(rows);
    const slotId = openSlot('Mine 1');
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toContain('Mine 1'));

    await socketEmits('disconnect');
    // Mine 1 changed while the socket was down; then Mine 2's event lands before the reconnect's read starts.
    rows[0]!.projectVisibility = 'project';
    await socketEmits('connect');
    await serverSends({ conversationId: 'Mine 2', projectId });
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));

    act(() => useChatStore.getState().updateSlot(slotId, { isOwner: true }));
    await settle();
    expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']);
    expect(titlesIn(yourSection())).not.toContain('Mine 1');
  });

  it('a socket not yet connected when the rail began listening reads the sections once on its first connect: a change before it reached nobody', async () => {
    fakeSocket.connected = false;
    const rows = world();
    serve(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));
    const before = listCalls();
    // Shared in another tab after the rail read its sections, before this tab's socket was up.
    rows[0]!.isShared = true;
    fakeSocket.connected = true;
    await socketEmits('connect');
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    expect(listCalls() - before).toBe(2);
    await socketEmits('connect');
    await settle();
    expect(listCalls() - before, 'only the first connect').toBe(2);
  });

  it('left before that read, with its first load still out: that load lands with the rows of before, and the next rail reads again', async () => {
    pageOpens();
    fakeSocket.connected = false;
    const rows = world();
    serve(rows);
    const read = h.listConversations.getMockImplementation()!;
    const answers: Array<() => void> = [];
    h.listConversations.mockImplementation(async (...args: unknown[]) => {
      const page = await read(...args);
      await new Promise<void>((answer) => answers.push(answer));
      return page;
    });
    const rail = renderRail();
    await waitFor(() => expect(answers).toHaveLength(2));
    rows[0]!.isShared = true;
    fakeSocket.connected = true;
    await socketEmits('connect');
    rail.unmount();
    await act(async () => answers.splice(0).forEach((answer) => answer()));

    h.listConversations.mockImplementation(read);
    renderRail();
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    act(() => void document.dispatchEvent(new Event('pointerdown')));
  });

  it('that read, while it waits for the page to open, is covered by the read for an event', async () => {
    pageOpens();
    fakeSocket.connected = false;
    const rows = world();
    serve(rows);
    renderRail();
    await waitFor(() => expect(titlesIn(yourSection())).toHaveLength(SHOWN));
    const before = listCalls();
    fakeSocket.connected = true;
    await socketEmits('connect');
    await settle();
    expect(listCalls() - before, 'it waits').toBe(0);
    rows[0]!.isShared = true;
    await serverSends({ conversationId: 'Mine 2', projectId });
    await waitFor(() => expect(titlesIn(sharedSection())).toEqual(['Mine 1', 'Already shared']));
    act(() => void document.dispatchEvent(new Event('pointerdown')));
    await settle();
    expect(listCalls() - before).toBe(2);
  });
});
