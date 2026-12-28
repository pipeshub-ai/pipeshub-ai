import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';

const h = vi.hoisted(() => ({
  handlers: new Map<string, Set<(payload: unknown) => void>>(),
  socketListeners: new Set<(socket: unknown) => void>(),
  fetchConversations: vi.fn(),
}));

/** A stand-in for the notification socket: `on`/`off` keep the handlers, `emit` calls them. */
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

/** The socket there is when a rail starts listening: none yet, or one not yet connected, on a page just opened. */
let socketAtStart: unknown = fakeSocket;

vi.mock('@/lib/socket/notification-socket', () => ({
  onNotificationSocket: (listener: (socket: unknown) => void) => {
    h.socketListeners.add(listener);
    listener(socketAtStart);
    return () => h.socketListeners.delete(listener);
  },
}));
vi.mock('@/chat/api', () => ({
  ChatApi: { fetchConversations: (...args: unknown[]) => h.fetchConversations(...args) },
}));

import { useChatStore } from '@/chat/store';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { PAGE_OPENING, pageOpens } from '@/lib/utils/page-opening';
import { resetSidebarConversationsForTests, useSidebarConversations } from '../use-sidebar-conversations';
import { CHAT_SECTION_CHANGED_EVENT, FIRST_CONNECT_READ, SECTION_CHANGE_SETTLE_MS } from '../section-change-events';

/*
 * The main rail (Your chats outside projects, and the chats shared with the user) is told by the same socket event as
 * the project rail: a chat moved into or out of a project, or shared with the user or taken from them. It reads its
 * lists once for a burst, once after the socket comes back from a drop, and once when the socket first connects after
 * the rail began listening (an event before that reached nobody). That last read waits until the page has opened, and a
 * little more (FIRST_CONNECT_READ): only the cases about the wait open a page here.
 */

const PAGINATION = { page: 1, limit: 10, totalCount: 0, totalPages: 0, hasNextPage: false, hasPrevPage: false };
const row = (id: string) =>
  ({ id, title: id, createdAt: '', updatedAt: '', isShared: false, sharedWith: [], isOwner: true }) as never;

/** The server's lists: a test changes them, as a change made elsewhere does. */
let owned: string[] = [];
let shared: string[] = [];

const emit = (event: string, payload?: unknown) =>
  act(() => {
    for (const handler of h.handlers.get(event) ?? []) handler(payload);
  });
const settle = () => act(() => new Promise((r) => setTimeout(r, SECTION_CHANGE_SETTLE_MS + 100)));
const reads = () => h.fetchConversations.mock.calls.length;
const ownedIds = () => useChatStore.getState().conversations.map((c) => c.id);
const sharedIds = () => useChatStore.getState().sharedConversations.map((c) => c.id);

describe('main rail: a chat moved into or out of a project, or shared with the user, elsewhere', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.handlers.clear();
    h.socketListeners.clear();
    resetSidebarConversationsForTests();
    FIRST_CONNECT_READ.spreadMs = 0;
    socketAtStart = fakeSocket;
    useChatStore.getState().reset();
    useServicesHealthStore.setState({ apiServerReachable: true });
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never);
    owned = ['Plain 1', 'Moving'];
    shared = [];
    h.fetchConversations.mockImplementation((_page: number, _limit: number, opts: { source: string }) =>
      Promise.resolve({
        conversations: (opts.source === 'owned' ? owned : shared).map(row),
        pagination: PAGINATION,
      }),
    );
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  async function shown() {
    const rail = renderHook(({ enabled }) => useSidebarConversations(enabled), { initialProps: { enabled: true } });
    await waitFor(() => expect(ownedIds()).toEqual(['Plain 1', 'Moving']));
    return rail;
  }

  it('reads its lists once for a burst: a chat moved into a project leaves Your chats, one moved out comes back', async () => {
    await shown();
    const before = reads();

    // Moved into a project in another tab: the server tells the owner with that project's id.
    owned = ['Plain 1'];
    for (let i = 0; i < 5; i += 1) await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'Moving', projectId: 'p-1' });
    await settle();
    expect(ownedIds()).toEqual(['Plain 1']);
    // One read of each list for the whole burst.
    expect(reads() - before).toBe(2);

    // Moved out again: the event names the project it left.
    owned = ['Plain 1', 'Moving'];
    await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'Moving', projectId: 'p-1' });
    await settle();
    expect(ownedIds()).toEqual(['Plain 1', 'Moving']);
    expect(reads() - before).toBe(4);
  });

  it('lists a project chat just shared with the user, and drops one taken from them', async () => {
    await shown();
    shared = ['From Ann'];
    await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'From Ann', projectId: 'p-1' });
    await waitFor(() => expect(sharedIds()).toEqual(['From Ann']));
    shared = [];
    await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'From Ann', projectId: 'p-1' });
    await waitFor(() => expect(sharedIds()).toEqual([]));
  });

  it('ignores an event that names no chat or no project', async () => {
    await shown();
    const before = reads();
    await emit(CHAT_SECTION_CHANGED_EVENT, { projectId: 'p-1' });
    await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'Moving' });
    await emit(CHAT_SECTION_CHANGED_EVENT, null);
    await settle();
    expect(reads()).toBe(before);
  });

  it('reads once when the socket comes back after a drop, and not on a connect with no drop', async () => {
    await shown();
    const before = reads();
    await emit('connect');
    await settle();
    expect(reads()).toBe(before);

    await emit('disconnect');
    owned = ['Plain 1'];
    await emit('connect');
    await settle();
    expect(ownedIds()).toEqual(['Plain 1']);
    expect(reads() - before).toBe(2);
  });

  it('two rails on screen read once per burst, and nothing listens once both are gone', async () => {
    const first = await shown();
    const second = renderHook(() => useSidebarConversations(true));
    const before = reads();
    expect(h.handlers.get(CHAT_SECTION_CHANGED_EVENT)?.size).toBe(1);

    await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'Moving', projectId: 'p-1' });
    await settle();
    expect(reads() - before).toBe(2);

    first.unmount();
    expect(h.handlers.get(CHAT_SECTION_CHANGED_EVENT)?.size).toBe(1);
    second.unmount();
    expect(h.handlers.get(CHAT_SECTION_CHANGED_EVENT)?.size ?? 0).toBe(0);
    expect(h.handlers.get('connect')?.size ?? 0).toBe(0);
  });

  it('a rail turned off (a project shows instead) stops listening', async () => {
    const rail = await shown();
    rail.rerender({ enabled: false });
    expect(h.handlers.get(CHAT_SECTION_CHANGED_EVENT)?.size ?? 0).toBe(0);
    const before = reads();
    await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'Moving', projectId: 'p-1' });
    await settle();
    expect(reads()).toBe(before);
  });

  it('reads once more after a first load that was out when the event came: it may have read the lists before the change', async () => {
    const answers: Array<() => void> = [];
    const serve = h.fetchConversations.getMockImplementation()!;
    h.fetchConversations.mockImplementation((...args: unknown[]) => new Promise((resolve) => answers.push(() => resolve(serve(...args)))));
    renderHook(() => useSidebarConversations(true));
    await waitFor(() => expect(reads()).toBe(2));
    owned = ['Plain 1'];
    await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'Moving', projectId: 'p-1' });
    await settle();
    expect(reads(), 'nothing new while the first load is out').toBe(2);
    h.fetchConversations.mockImplementation(serve);
    await act(async () => {
      for (const answer of answers.splice(0)) answer();
    });
    await waitFor(() => expect(ownedIds()).toEqual(['Plain 1']));
    expect(reads()).toBe(4);
  });

  const handOver = (socket: unknown) =>
    act(() => {
      h.handlers.clear();
      for (const listener of h.socketListeners) listener(socket);
    });

  // As the app replaces it (a new token): the old socket drops, the listeners hear "none", then the new socket.
  it('a socket that replaces the one listened on reads once: when it connects, or at once if it is already up', async () => {
    await shown();
    const before = reads();
    await emit('disconnect');
    await handOver(null);
    await handOver({ ...fakeSocket, connected: false });
    await settle();
    expect(reads() - before, 'not before it connects').toBe(0);
    owned = ['Plain 1'];
    await emit('connect');
    await settle();
    expect(ownedIds()).toEqual(['Plain 1']);
    expect(reads() - before).toBe(2);
    await emit('connect');
    await settle();
    expect(reads() - before, 'one read per hand-over').toBe(2);

    await emit('disconnect');
    await handOver(null);
    await handOver({ ...fakeSocket, connected: true });
    await settle();
    expect(reads() - before, 'already up: at once').toBe(4);
    await emit('connect');
    await settle();
    expect(reads() - before, 'and not again on a connect with no drop').toBe(4);
  });

  it('a socket not yet connected when the rail began listening reads once on its first connect: a change before it reached nobody', async () => {
    socketAtStart = { ...fakeSocket, connected: false };
    await shown();
    const before = reads();
    // Moved into a project in another tab after the rail read its lists, before this tab's socket was up.
    owned = ['Plain 1'];
    await emit('connect');
    await settle();
    expect(ownedIds()).toEqual(['Plain 1']);
    expect(reads() - before, 'one read of each list').toBe(2);
    await emit('connect');
    await settle();
    expect(reads() - before, 'only the first connect').toBe(2);
  });

  it('the first connect while the first load is out reads once more after it, never more: 4 requests on that page load', async () => {
    socketAtStart = { ...fakeSocket, connected: false };
    const answers: Array<() => void> = [];
    const serve = h.fetchConversations.getMockImplementation()!;
    h.fetchConversations.mockImplementation((...args: unknown[]) => new Promise((resolve) => answers.push(() => resolve(serve(...args)))));
    renderHook(() => useSidebarConversations(true));
    await waitFor(() => expect(reads()).toBe(2));
    owned = ['Plain 1'];
    await emit('connect');
    await settle();
    h.fetchConversations.mockImplementation(serve);
    await act(async () => {
      for (const answer of answers.splice(0)) answer();
    });
    await waitFor(() => expect(ownedIds()).toEqual(['Plain 1']));
    await settle();
    expect(reads()).toBe(4);
  });

  it('no socket yet when the rail began listening: the first one reads once, at once if it is up', async () => {
    socketAtStart = null;
    await shown();
    const before = reads();
    owned = ['Plain 1'];
    await handOver({ ...fakeSocket, connected: true });
    await settle();
    expect(ownedIds()).toEqual(['Plain 1']);
    expect(reads() - before).toBe(2);
  });

  it('a socket already connected when the rail began listening reads nothing more than the first load', async () => {
    await shown();
    await settle();
    expect(reads(), 'the first load: one read of each list').toBe(2);
  });

  describe('the read after the first connect waits until the page has opened', () => {
    const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms));
    const sources = () => h.fetchConversations.mock.calls.map(([, , opts]) => (opts as { source: string }).source);
    const LONGEST = PAGE_OPENING.afterMs + PAGE_OPENING.spreadMs + 5_000;
    const press = () => act(() => void document.dispatchEvent(new Event('pointerdown')));

    beforeEach(() => {
      vi.useFakeTimers();
      FIRST_CONNECT_READ.spreadMs = 5_000;
      socketAtStart = { ...fakeSocket, connected: false };
      pageOpens();
    });
    afterEach(press);

    /** A page whose lists were read before its socket came up. */
    async function openedBeforeTheSocket() {
      const rail = renderHook(({ enabled }) => useSidebarConversations(enabled), { initialProps: { enabled: true } });
      await wait(10);
      expect(reads()).toBe(2);
      return rail;
    }

    it('and still finds what changed before it', async () => {
      await openedBeforeTheSocket();
      owned = ['Plain 1'];
      await emit('connect');
      await wait(PAGE_OPENING.afterMs - 100);
      expect(reads(), 'not with everything else a page asks for as it opens').toBe(2);
      await wait(LONGEST);
      expect(reads()).toBe(4);
      expect(ownedIds()).toEqual(['Plain 1']);
      await wait(60_000);
      expect(reads(), 'once').toBe(4);
    });

    it('waits for the lists themselves, however long a busy server takes over them, and not for a person who is there', async () => {
      const answers: Array<() => void> = [];
      const serve = h.fetchConversations.getMockImplementation()!;
      h.fetchConversations.mockImplementation(async (...args: unknown[]) => {
        await new Promise<void>((answer) => answers.push(answer));
        return serve(...args);
      });
      renderHook(() => useSidebarConversations(true));
      await emit('connect');
      await wait(LONGEST);
      expect(reads(), 'the first two are still out').toBe(2);
      await act(async () => answers.splice(0).forEach((answer) => answer()));
      await wait(PAGE_OPENING.afterMs - 100);
      expect(reads()).toBe(2);
      press();
      await wait(FIRST_CONNECT_READ.spreadMs);
      expect(reads()).toBe(4);
    });

    it('but not once something is heard: an event, or a line that was lost, is read at once and covers it', async () => {
      await openedBeforeTheSocket();
      await emit('connect');
      owned = ['Plain 1'];
      await emit(CHAT_SECTION_CHANGED_EVENT, { conversationId: 'Moving', projectId: 'p-1' });
      await wait(SECTION_CHANGE_SETTLE_MS + 10);
      expect(ownedIds()).toEqual(['Plain 1']);
      await wait(60_000);
      expect(reads(), 'one more read of each list').toBe(4);

      await emit('disconnect');
      await emit('connect');
      await wait(SECTION_CHANGE_SETTLE_MS + 10);
      expect(reads(), 'a lost line does not wait').toBe(6);
    });

    it('leaves out a list that was asked for after the connect: Your chats, which waited for the flags', async () => {
      useFeatureFlagsStore.setState({ flags: null } as never);
      renderHook(() => useSidebarConversations(true));
      await wait(10);
      expect(sources()).toEqual(['shared']);
      await emit('connect');
      await wait(10);
      act(() => useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never));
      await wait(20_000);
      expect(sources()).toEqual(['shared', 'owned', 'shared']);
    });

    it('a rail left before that read counts as behind: the next one reads its lists, however fresh they are', async () => {
      const rail = await openedBeforeTheSocket();
      await emit('connect');
      rail.rerender({ enabled: false });
      await wait(LONGEST);
      expect(reads(), 'nothing is read for a rail that is not shown').toBe(2);
      owned = ['Plain 1'];
      rail.rerender({ enabled: true });
      await wait(10);
      expect(reads()).toBe(4);
      expect(ownedIds()).toEqual(['Plain 1']);
    });

    it('also when its first load was still out as it was left, and lands after that with the rows of before', async () => {
      const answers: Array<() => void> = [];
      const serve = h.fetchConversations.getMockImplementation()!;
      h.fetchConversations.mockImplementation(async (...args: unknown[]) => {
        const read = await serve(...args);
        await new Promise<void>((answer) => answers.push(answer));
        return read;
      });
      const rail = renderHook(({ enabled }) => useSidebarConversations(enabled), { initialProps: { enabled: true } });
      await wait(10);
      owned = ['Plain 1'];
      await emit('connect');
      await wait(10);
      rail.rerender({ enabled: false });
      await wait(10);
      await act(async () => answers.splice(0).forEach((answer) => answer()));
      expect(ownedIds()).toEqual(['Plain 1', 'Moving']);

      h.fetchConversations.mockImplementation(serve);
      rail.rerender({ enabled: true });
      await wait(10);
      expect(ownedIds()).toEqual(['Plain 1']);
    });
  });
});
