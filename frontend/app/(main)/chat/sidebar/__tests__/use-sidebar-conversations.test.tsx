import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';

import { useChatStore } from '@/chat/store';
import { useServicesHealthStore } from '@/lib/store/services-health-store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
import { chatSlots, useAuthStore } from '@/config';
import { clearSessionCache } from '@/lib/api/session-cache';
import { SIDEBAR_LISTS_STALE_MS } from '../../constants';
import {
  loadSidebarConversations,
  refreshSidebarList,
  resetSidebarConversationsForTests,
  useSidebarConversations,
} from '../use-sidebar-conversations';

const fetchConversations = vi.fn();
vi.mock('@/chat/api', () => ({
  ChatApi: {
    fetchConversations: (...args: unknown[]) => fetchConversations(...args),
  },
}));

// The org switch refetches the flags (onSessionEnd); answer it as the server would. An unmocked request does not
// settle under fake timers, so the flags stayed null and Your chats waited on them.
vi.mock('@/lib/api/axios-instance', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/lib/api/axios-instance')>();
  return { ...actual, apiClient: { ...actual.apiClient, get: vi.fn(async () => ({ data: { featureFlags: {} } })) } };
});

const PAGINATION = {
  page: 1,
  limit: 10,
  totalCount: 0,
  totalPages: 0,
  hasNextPage: false,
  hasPrevPage: false,
};

const row = (id: string) =>
  ({ id, title: `Chat ${id}`, createdAt: '', updatedAt: '', isShared: false, sharedWith: [], isOwner: true }) as never;

/** A response the test answers when it wants to, so it can look at the rail while the request is out. */
function held() {
  let answer: (value: unknown) => void = () => {};
  const promise = new Promise((resolve) => {
    answer = resolve;
  });
  return { promise, answer: (conversations: unknown[]) => answer({ conversations, pagination: PAGINATION }) };
}

/** Lists that loaded `ageMs` ago, as a rail left them. */
function listsLoaded(ids: string[], ageMs: number) {
  useChatStore.setState({ conversations: ids.map(row), conversationsLoadedAt: Date.now() - ageMs });
}

describe('useSidebarConversations', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetSidebarConversationsForTests();
    useChatStore.getState().reset();
    useServicesHealthStore.setState({ apiServerReachable: true });
    // The flags are read (Projects off), as they are once the app has started.
    useFeatureFlagsStore.setState({ flags: {} } as never);
    fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
  });

  afterEach(() => cleanup());

  it('loads owned and shared recents when the sidebar mounts', async () => {
    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(2));
    expect(fetchConversations).toHaveBeenCalledWith(1, expect.any(Number), {
      source: 'owned',
      excludeProjectChats: false,
    });
    expect(fetchConversations).toHaveBeenCalledWith(1, expect.any(Number), { source: 'shared' });
  });

  it('leaves project chats out of Recents while Projects is on, since they list under their project', async () => {
    useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never);
    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(2));
    expect(fetchConversations).toHaveBeenCalledWith(1, expect.any(Number), {
      source: 'owned',
      excludeProjectChats: true,
    });
  });

  it('marks the conversation list as failed when it cannot be loaded', async () => {
    fetchConversations.mockRejectedValue(new Error('Request failed with status code 500'));
    vi.spyOn(console, 'error').mockImplementation(() => {});
    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(useChatStore.getState().conversationsError).toBeTruthy());
    expect(useChatStore.getState().isConversationsLoading).toBe(false);
  });

  it('shows the skeleton for the first load only, and stamps when the lists arrived', async () => {
    const owned = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? owned.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(useChatStore.getState().isConversationsLoading).toBe(true));
    await act(async () => owned.answer([row('a')]));

    expect(useChatStore.getState().isConversationsLoading).toBe(false);
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['a']);
    expect(useChatStore.getState().conversationsLoadedAt).not.toBeNull();
  });

  it('a rail mounted again within 30 s shows its lists as they are and asks for nothing', async () => {
    const first = renderHook(() => useSidebarConversations());
    await waitFor(() => expect(useChatStore.getState().conversationsLoadedAt).not.toBeNull());
    first.unmount();

    renderHook(() => useSidebarConversations());

    expect(fetchConversations).toHaveBeenCalledTimes(2);
  });

  it('a rail mounted with stale lists refreshes them in the background: rows stay, no skeleton, no error toast', async () => {
    listsLoaded(['a', 'b'], SIDEBAR_LISTS_STALE_MS + 1);
    const owned = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? owned.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );

    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(2));
    expect(fetchConversations).toHaveBeenCalledWith(1, expect.any(Number), {
      source: 'owned',
      excludeProjectChats: false,
      suppressErrorToast: true,
    });
    expect(useChatStore.getState().isConversationsLoading).toBe(false);
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['a', 'b']);

    await act(async () => owned.answer([row('c'), row('a')]));
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['c', 'a']);
  });

  it('one load on mount, even when earlier changes bumped the version', async () => {
    useChatStore.setState({ conversationsVersion: 3 });

    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(useChatStore.getState().conversationsLoadedAt).not.toBeNull());
    expect(fetchConversations).toHaveBeenCalledTimes(2);
  });

  it('a bump while mounted refreshes once; bumps during that load run it once more, not once each', async () => {
    renderHook(() => useSidebarConversations());
    await waitFor(() => expect(useChatStore.getState().conversationsLoadedAt).not.toBeNull());
    fetchConversations.mockClear();
    const owned = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? owned.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );

    act(() => useChatStore.getState().bumpConversationsVersion());
    act(() => useChatStore.getState().bumpConversationsVersion());
    act(() => useChatStore.getState().bumpConversationsVersion());
    expect(fetchConversations).toHaveBeenCalledTimes(2);

    fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
    await act(async () => owned.answer([]));
    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(4));
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(fetchConversations).toHaveBeenCalledTimes(4);
  });

  it('a refresh that fails keeps the rows and says nothing', async () => {
    listsLoaded(['a'], SIDEBAR_LISTS_STALE_MS + 1);
    fetchConversations.mockRejectedValue(new Error('Request failed with status code 500'));
    const errors = vi.spyOn(console, 'error').mockImplementation(() => {});

    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(2));
    await act(async () => {
      await loadSidebarConversations();
    });
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['a']);
    expect(useChatStore.getState().conversationsError).toBeNull();
    expect(errors).not.toHaveBeenCalled();
  });

  it('the window coming back into focus refreshes stale lists only', async () => {
    renderHook(() => useSidebarConversations());
    await waitFor(() => expect(useChatStore.getState().conversationsLoadedAt).not.toBeNull());
    fetchConversations.mockClear();

    act(() => {
      window.dispatchEvent(new Event('focus'));
    });
    expect(fetchConversations).not.toHaveBeenCalled();

    useChatStore.setState({ conversationsLoadedAt: Date.now() - SIDEBAR_LISTS_STALE_MS - 1 });
    act(() => {
      window.dispatchEvent(new Event('focus'));
    });
    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(2));
  });

  it('a bump while no rail is mounted makes the next mount load, even within 30 s', async () => {
    const first = renderHook(() => useSidebarConversations());
    await waitFor(() => expect(useChatStore.getState().conversationsLoadedAt).not.toBeNull());
    first.unmount();
    act(() => useChatStore.getState().bumpConversationsVersion());
    expect(fetchConversations).toHaveBeenCalledTimes(2);

    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(4));
  });
});

describe('a reload: Your chats is read once, after the flags', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetSidebarConversationsForTests();
    useChatStore.getState().reset();
    useServicesHealthStore.setState({ apiServerReachable: true });
    useFeatureFlagsStore.setState({ flags: null } as never);
    fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
  });

  it('reads Shared chats at once and Your chats once the flags are known, with Projects as they say', async () => {
    renderHook(() => useSidebarConversations());

    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(1));
    expect(fetchConversations).toHaveBeenCalledWith(1, expect.any(Number), { source: 'shared' });

    act(() => useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never));

    await waitFor(() => expect(useChatStore.getState().conversationsLoadedAt).not.toBeNull());
    expect(fetchConversations).toHaveBeenCalledTimes(2);
    expect(fetchConversations).toHaveBeenCalledWith(1, expect.any(Number), { source: 'owned', excludeProjectChats: true });
  });

  it('Projects turned on later reads Your chats again', async () => {
    useFeatureFlagsStore.setState({ flags: {} } as never);
    renderHook(() => useSidebarConversations());
    await waitFor(() => expect(useChatStore.getState().conversationsLoadedAt).not.toBeNull());
    fetchConversations.mockClear();

    act(() => useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never));

    await waitFor(() =>
      expect(fetchConversations).toHaveBeenCalledWith(1, expect.any(Number), {
        source: 'owned',
        excludeProjectChats: true,
        suppressErrorToast: true,
      }),
    );
  });
});

/** A list the server pages as it does: pins first, then newest activity; `limit` rows a page. */
function pagedList(pinned: number, others: number) {
  const rows = [
    ...Array.from({ length: pinned }, (_, i) => ({ ...(row(`p${i + 1}`) as object), isPinned: true })),
    ...Array.from({ length: others }, (_, i) => row(`r${i + 1}`) as object),
  ];
  return (page: number, limit: number) =>
    Promise.resolve({
      conversations: rows.slice((page - 1) * limit, page * limit),
      pagination: { ...PAGINATION, page, limit, hasNextPage: page * limit < rows.length },
    });
}

describe('every pin of a list reaches the rail, with five unpinned chats under them', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetSidebarConversationsForTests();
    useChatStore.getState().reset();
    useServicesHealthStore.setState({ apiServerReachable: true });
    useFeatureFlagsStore.setState({ flags: {} } as never);
  });

  const pagesRead = (source: string) =>
    fetchConversations.mock.calls.filter(([, , opts]) => (opts as { source: string }).source === source).map(([n]) => n);
  const ids = (list: Array<{ id: string; isPinned?: boolean }>) => list.map((c) => `${c.id}${c.isPinned ? '*' : ''}`);

  it('12 pinned over a page of 10: reads on until five unpinned are in, so all 12 pins and the others reach the rail', async () => {
    const shared = pagedList(12, 8);
    fetchConversations.mockImplementation((n: number, limit: number, opts: { source: string }) =>
      opts.source === 'shared' ? shared(n, limit) : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );

    await loadSidebarConversations();

    expect(pagesRead('shared')).toEqual([1, 2]);
    expect(pagesRead('owned')).toEqual([1]);
    const { sharedConversations, sharedPagination } = useChatStore.getState();
    expect(ids(sharedConversations).filter((id) => id.endsWith('*'))).toHaveLength(12);
    expect(ids(sharedConversations).slice(12)).toEqual(['r1', 'r2', 'r3', 'r4', 'r5', 'r6', 'r7', 'r8']);
    expect(sharedPagination?.hasNextPage).toBe(false);
  });

  it('a first page with five unpinned chats is read alone, its next page left to More', async () => {
    const owned = pagedList(5, 20);
    fetchConversations.mockImplementation((n: number, limit: number, opts: { source: string }) =>
      opts.source === 'owned' ? owned(n, limit) : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );

    await loadSidebarConversations();

    expect(pagesRead('owned')).toEqual([1]);
    expect(useChatStore.getState().conversations).toHaveLength(10);
    expect(useChatStore.getState().pagination?.hasNextPage).toBe(true);
  });

  describe('slots that follow more chats than the rail keeps', () => {
    const readRailFirst = vi.fn((source: string, read: (limit?: number) => Promise<unknown>) => (source === 'shared' ? read(50) : read()));
    const before = chatSlots.readRailFirst;
    beforeEach(() => {
      chatSlots.readRailFirst = readRailFirst as never;
    });
    afterEach(() => {
      chatSlots.readRailFirst = before;
    });
    const limits = () => fetchConversations.mock.calls.map(([n, limit, opts]) => `${(opts as { source: string }).source} ${n}/${limit}`).sort();

    it('read them with its first request, of which it keeps what it would have read itself; a refresh asks for its own rows', async () => {
      const shared = pagedList(7, 40);
      fetchConversations.mockImplementation((n: number, limit: number, opts: { source: string }) =>
        opts.source === 'shared' ? shared(n, limit) : Promise.resolve({ conversations: [], pagination: PAGINATION }),
      );

      await loadSidebarConversations();

      expect(limits()).toEqual(['owned 1/10', 'shared 1/50']);
      const kept = useChatStore.getState();
      // Seven pins and three others are a page of ten: too few others, so two pages of it, as ever.
      expect(kept.sharedConversations).toHaveLength(20);
      expect(kept.sharedPagination?.hasNextPage).toBe(true);

      fetchConversations.mockClear();
      await loadSidebarConversations();
      expect(limits()).toEqual(['owned 1/10', 'shared 1/10', 'shared 2/10']);
      expect(useChatStore.getState().sharedConversations).toEqual(kept.sharedConversations);
    });

    it('a list with no more than its first page ends there, and one full of pins goes on after the rows it has', async () => {
      const shared = pagedList(52, 6);
      fetchConversations.mockImplementation((n: number, limit: number, opts: { source: string }) =>
        opts.source === 'shared' ? shared(n, limit) : Promise.resolve({ conversations: [row('own')], pagination: PAGINATION }),
      );

      await loadSidebarConversations();

      expect(limits()).toEqual(['owned 1/10', 'shared 1/50', 'shared 6/10']);
      expect(useChatStore.getState().sharedConversations).toHaveLength(58);
      expect(useChatStore.getState().sharedPagination?.hasNextPage).toBe(false);
      expect(useChatStore.getState().pagination?.hasNextPage).toBe(false);
    });

    it('a number of rows that fills no page is read as whole pages, so the next page leaves none out', async () => {
      readRailFirst.mockImplementationOnce((_source, read) => read()).mockImplementationOnce((_source, read) => read(25));
      const shared = pagedList(32, 6);
      fetchConversations.mockImplementation((n: number, limit: number, opts: { source: string }) =>
        opts.source === 'shared' ? shared(n, limit) : Promise.resolve({ conversations: [], pagination: PAGINATION }),
      );

      await loadSidebarConversations();

      expect(limits()).toEqual(['owned 1/10', 'shared 1/30', 'shared 4/10']);
      expect(useChatStore.getState().sharedConversations).toHaveLength(38);
    });
  });

  it('a list that is all pins reads to its end', async () => {
    const owned = pagedList(23, 0);
    fetchConversations.mockImplementation((n: number, limit: number, opts: { source: string }) =>
      opts.source === 'owned' ? owned(n, limit) : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );

    await loadSidebarConversations();

    expect(pagesRead('owned')).toEqual([1, 2, 3]);
    expect(useChatStore.getState().conversations).toHaveLength(23);
  });

  it('a refresh of one list reads on the same way', async () => {
    useChatStore.setState({ conversationsLoadedAt: Date.now() });
    const shared = pagedList(12, 8);
    fetchConversations.mockImplementation((n: number, limit: number) => shared(n, limit));

    await refreshSidebarList('shared');

    expect(pagesRead('shared')).toEqual([1, 2]);
    expect(useChatStore.getState().sharedConversations).toHaveLength(20);
  });

  it('a chat that moves up between two pages is listed once', async () => {
    // r1 had a new message between the two reads, so page 2 brings it again, on top.
    const first = pagedList(9, 6);
    fetchConversations.mockImplementation((n: number, limit: number, opts: { source: string }) => {
      if (opts.source !== 'owned') return Promise.resolve({ conversations: [], pagination: PAGINATION });
      return n === 1 ? first(1, limit) : first(2, limit).then((r) => ({ ...r, conversations: [row('r1'), ...r.conversations] }));
    });

    await loadSidebarConversations();

    const listed = ids(useChatStore.getState().conversations);
    expect(new Set(listed).size).toBe(listed.length);
    expect(listed.filter((id) => id === 'r1')).toHaveLength(1);
  });
});

describe('refreshSidebarList: one list, when only it can have changed', () => {
  beforeEach(async () => {
    vi.clearAllMocks();
    resetSidebarConversationsForTests();
    useChatStore.getState().reset();
    useServicesHealthStore.setState({ apiServerReachable: true });
    fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
  });

  it('reads Shared chats alone, and a chat that moved there leaves Your chats', async () => {
    listsLoaded(['a', 'b'], 0);
    fetchConversations.mockResolvedValue({ conversations: [row('b'), row('s')], pagination: PAGINATION });

    await act(async () => {
      await refreshSidebarList('shared');
    });

    expect(fetchConversations).toHaveBeenCalledTimes(1);
    expect(fetchConversations).toHaveBeenCalledWith(1, expect.any(Number), { source: 'shared', suppressErrorToast: true });
    expect(useChatStore.getState().sharedConversations.map((c) => c.id)).toEqual(['b', 's']);
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['a']);
  });

  it('asks nothing before the rail has loaded at all', async () => {
    await refreshSidebarList('shared');
    expect(fetchConversations).not.toHaveBeenCalled();
  });

  it('a failed read keeps the rows', async () => {
    listsLoaded(['a'], 0);
    useChatStore.setState({ sharedConversations: [row('s')] });
    fetchConversations.mockRejectedValue(new Error('500'));

    await refreshSidebarList('shared');

    expect(useChatStore.getState().sharedConversations.map((c) => c.id)).toEqual(['s']);
  });
});

describe('signing out', () => {
  const b64 = (value: unknown) => btoa(JSON.stringify(value)).replace(/=+$/, '');
  const tokenFor = (userId: string) => `${b64({ alg: 'HS256' })}.${b64({ userId })}.sig`;

  beforeEach(async () => {
    vi.clearAllMocks();
    resetSidebarConversationsForTests();
    useChatStore.getState().reset();
    useServicesHealthStore.setState({ apiServerReachable: true });
    useFeatureFlagsStore.setState({ flags: {} } as never);
    useAuthStore.setState({ accessToken: tokenFor('user-a'), isAuthenticated: true } as never);
    fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
    // The watch starts with the first load, as it does when a rail first loads its lists.
    await loadSidebarConversations();
    vi.clearAllMocks();
    fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
  });

  afterEach(() => {
    cleanup();
    useAuthStore.setState({ accessToken: null, isAuthenticated: false } as never);
  });

  it('clears every rail list, so the next person never sees these titles', () => {
    useChatStore.setState({
      conversations: [row('a')],
      sharedConversations: [row('s')],
      conversationsLoadedAt: Date.now(),
      agentConversations: [row('g')],
      agentConversationsAgentId: 'agent-1',
      isMoreChatsPanelOpen: true,
      moreChatsSectionType: 'your',
    });

    act(() => useAuthStore.setState({ accessToken: null, isAuthenticated: false } as never));

    const state = useChatStore.getState();
    expect(state.conversations).toEqual([]);
    expect(state.sharedConversations).toEqual([]);
    expect(state.conversationsLoadedAt).toBeNull();
    expect(state.agentConversations).toEqual([]);
    expect(state.agentConversationsAgentId).toBeNull();
    expect(state.isMoreChatsPanelOpen).toBe(false);
  });

  it('a token refresh for the same person keeps the lists', () => {
    useChatStore.setState({ conversations: [row('a')], conversationsLoadedAt: Date.now() });

    act(() => useAuthStore.setState({ accessToken: tokenFor('user-a') } as never));

    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['a']);
  });

  it("the next person's rail loads their own lists, even while the last person's load is still out", async () => {
    let answerA: (value: unknown) => void = () => {};
    const heldA = new Promise((resolve) => (answerA = resolve));
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? heldA : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    // The last person's rail has nothing yet: its first load is the one still out.
    useChatStore.setState({ conversationsLoadedAt: null });
    const railA = renderHook(() => useSidebarConversations());
    expect(fetchConversations).toHaveBeenCalledTimes(2);
    railA.unmount();

    // Signed out and someone else signed in, with no page load between (the desktop app).
    act(() => useAuthStore.setState({ accessToken: null, isAuthenticated: false } as never));
    act(() => useAuthStore.setState({ accessToken: tokenFor('user-b'), isAuthenticated: true } as never));
    fetchConversations.mockImplementation(async (_p: number, _l: number, opts: { source: string }) => ({
      conversations: opts.source === 'owned' ? [row('b1')] : [],
      pagination: PAGINATION,
    }));
    renderHook(() => useSidebarConversations());
    await act(async () => {
      answerA({ conversations: [row('a1')], pagination: PAGINATION });
      await new Promise((resolve) => setTimeout(resolve, 30));
    });

    const state = useChatStore.getState();
    expect(fetchConversations).toHaveBeenCalledTimes(4);
    expect(state.conversations.map((c) => c.id)).toEqual(['b1']);
    expect(state.isConversationsLoading).toBe(false);
  });

  it("a load dropped at the change of person never runs again in place of the next person's own", async () => {
    const ownedA = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? ownedA.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    void loadSidebarConversations();
    act(() => useAuthStore.setState({ accessToken: tokenFor('user-b'), isAuthenticated: true } as never));
    const ownedB = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? ownedB.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    void loadSidebarConversations();
    // A chat changed while the next person's load was out: their lists load once more after it.
    void loadSidebarConversations({ again: true });
    fetchConversations.mockImplementation(async (_p: number, _l: number, opts: { source: string }) => ({
      conversations: opts.source === 'owned' ? [row('b-new')] : [],
      pagination: PAGINATION,
    }));

    await act(async () => {
      ownedA.answer([row('a1')]);
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    await act(async () => ownedB.answer([row('b-old')]));
    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(6));

    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['b-new']);
  });

  it("a one-list refresh still out at the change of person is dropped: the next person's starts at once", async () => {
    await loadSidebarConversations();
    const sharedA = held();
    fetchConversations.mockImplementation(() => sharedA.promise);
    void refreshSidebarList('shared');
    expect(fetchConversations).toHaveBeenCalledTimes(3);

    act(() => useAuthStore.setState({ accessToken: tokenFor('user-b'), isAuthenticated: true } as never));
    fetchConversations.mockResolvedValue({ conversations: [], pagination: PAGINATION });
    await loadSidebarConversations();
    const sharedB = held();
    fetchConversations.mockImplementation(() => sharedB.promise);
    void refreshSidebarList('shared');
    expect(fetchConversations).toHaveBeenCalledTimes(6);

    // The last person's answer lands: dropped, and the next person's refresh is still the one out.
    await act(async () => sharedA.answer([row('a-shared')]));
    void refreshSidebarList('shared');
    expect(fetchConversations).toHaveBeenCalledTimes(6);
    fetchConversations.mockResolvedValue({ conversations: [row('b-shared')], pagination: PAGINATION });
    await act(async () => sharedB.answer([]));
    await waitFor(() => expect(fetchConversations).toHaveBeenCalledTimes(7));
    await waitFor(() => expect(useChatStore.getState().sharedConversations.map((c) => c.id)).toEqual(['b-shared']));
  });

  it("the last person's first load landing late leaves the next person's skeleton on", async () => {
    const ownedA = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? ownedA.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    // The last person's rail has nothing yet: its first load is the one still out.
    useChatStore.setState({ conversationsLoadedAt: null });
    void loadSidebarConversations();
    expect(useChatStore.getState().isConversationsLoading).toBe(true);

    act(() => useAuthStore.setState({ accessToken: null, isAuthenticated: false } as never));
    act(() => useAuthStore.setState({ accessToken: tokenFor('user-b'), isAuthenticated: true } as never));
    const ownedB = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? ownedB.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    void loadSidebarConversations();
    await act(async () => {
      ownedA.answer([row('a1')]);
      await new Promise((resolve) => setTimeout(resolve, 20));
    });

    expect(useChatStore.getState().conversations).toEqual([]);
    expect(useChatStore.getState().isConversationsLoading).toBe(true);

    await act(async () => {
      ownedB.answer([row('b1')]);
      await new Promise((resolve) => setTimeout(resolve, 20));
    });
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['b1']);
    expect(useChatStore.getState().isConversationsLoading).toBe(false);
  });

  it('a sign-out with nobody signing in leaves no skeleton on when the last load lands', async () => {
    const ownedA = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? ownedA.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    useChatStore.setState({ conversationsLoadedAt: null });
    const loading = loadSidebarConversations();

    act(() => useAuthStore.setState({ accessToken: null, isAuthenticated: false } as never));
    await act(async () => {
      ownedA.answer([row('a1')]);
      await loading;
    });

    expect(useChatStore.getState().isConversationsLoading).toBe(false);
    expect(useChatStore.getState().conversations).toEqual([]);
  });

  it('drops a load that lands after the person signed out', async () => {
    const owned = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? owned.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    const loading = loadSidebarConversations();

    act(() => useAuthStore.setState({ accessToken: tokenFor('user-b') } as never));
    await act(async () => {
      owned.answer([row('a')]);
      await loading;
    });

    expect(useChatStore.getState().conversations).toEqual([]);
    expect(useChatStore.getState().conversationsLoadedAt).toBeNull();
  });
});

/** The rail's lists over time, as main pinned them: edits kept on a remount, the newest answer kept, failures. */
describe('the rail over time: a remount, a late older answer, a server that keeps failing', () => {
  const titled = (id: string, title: string) => ({ ...(row(id) as object), title }) as never;
  /** Answers Your chats with `owned`, Shared chats with nothing. */
  const answerOwned = (...owned: unknown[]) =>
    fetchConversations.mockImplementation(async (_p: number, _l: number, opts: { source: string }) => ({
      conversations: opts.source === 'owned' ? owned : [],
      pagination: PAGINATION,
    }));
  const titles = () => useChatStore.getState().conversations.map((c) => c.title);

  /** Lets the loads settle while `ms` pass. */
  async function settle(ms = 20) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(ms);
    });
  }

  async function mount() {
    const view = renderHook(() => useSidebarConversations());
    await settle();
    return view;
  }

  async function focusWindow() {
    act(() => {
      window.dispatchEvent(new Event('focus'));
    });
    await settle();
  }

  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    resetSidebarConversationsForTests();
    useChatStore.getState().reset();
    useServicesHealthStore.setState({ apiServerReachable: true });
    useFeatureFlagsStore.setState({ flags: {} } as never);
    answerOwned(titled('a', 'A'));
  });

  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it('keeps edits made since the last fetch when it remounts within the window', async () => {
    const first = await mount();
    act(() => useChatStore.getState().renameConversation('a', 'Renamed'));
    first.unmount();
    await settle(5_000);
    await mount();

    expect(fetchConversations).toHaveBeenCalledTimes(2);
    expect(titles()).toEqual(['Renamed']);
  });

  it('keeps the newest answer when an older request lands after it', async () => {
    const older = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? older.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    await mount();

    answerOwned(titled('new', 'New'));
    act(() => useChatStore.getState().bumpConversationsVersion());
    await settle();
    await act(async () => older.answer([titled('old', 'Old')]));
    await settle();

    expect(titles()).toEqual(['New']);
  });

  it('asks again at most once per focus while the server keeps failing, and never on its own', async () => {
    fetchConversations.mockRejectedValue(new Error('500'));
    vi.spyOn(console, 'error').mockImplementation(() => {});
    await mount();
    expect(useChatStore.getState().conversationsError).toBeTruthy();
    await settle(60_000);
    expect(fetchConversations).toHaveBeenCalledTimes(2);

    await focusWindow();
    expect(fetchConversations).toHaveBeenCalledTimes(4);
    await focusWindow();
    expect(fetchConversations).toHaveBeenCalledTimes(4);

    await settle(5_000);
    await focusWindow();
    expect(fetchConversations).toHaveBeenCalledTimes(6);
  });

  it('shows no failure while the API server is unreachable', async () => {
    useServicesHealthStore.setState({ apiServerReachable: false });
    fetchConversations.mockRejectedValue(new Error('Network Error'));
    await mount();

    expect(useChatStore.getState().conversationsError).toBeNull();
  });

  it('clears the failure once a later fetch succeeds', async () => {
    fetchConversations.mockRejectedValueOnce(new Error('500'));
    vi.spyOn(console, 'error').mockImplementation(() => {});
    const first = await mount();
    expect(useChatStore.getState().conversationsError).toBeTruthy();
    first.unmount();

    await mount();
    expect(useChatStore.getState().conversationsError).toBeNull();
    expect(titles()).toEqual(['A']);
  });

  it("drops an answer still out at the org switch, and shows the next org's lists", async () => {
    const older = held();
    fetchConversations.mockImplementation((_p: number, _l: number, opts: { source: string }) =>
      opts.source === 'owned' ? older.promise : Promise.resolve({ conversations: [], pagination: PAGINATION }),
    );
    await mount();

    answerOwned(titled('next', 'Next org'));
    act(() => clearSessionCache({ refetch: true }));
    await settle();
    await act(async () => older.answer([titled('last', 'Last org')]));
    await settle();

    expect(titles()).toEqual(['Next org']);
  });

  it('still refreshes after a write once the org was switched on this screen', async () => {
    await mount();
    answerOwned(titled('b', 'B'));
    act(() => clearSessionCache({ refetch: true }));
    await settle();
    expect(titles()).toEqual(['B']);

    answerOwned(titled('c', 'C'), titled('b', 'B'));
    act(() => useChatStore.getState().bumpConversationsVersion());
    await settle();

    expect(fetchConversations).toHaveBeenCalledTimes(6);
    expect(titles()).toEqual(['C', 'B']);
  });
});

describe('a chat still being answered, when a list read does not hold it', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useChatStore.getState().reset();
    resetSidebarConversationsForTests();
  });

  /** A new chat as `streamMessageForSlot` leaves it once the server has named it. */
  function answering(id: string): string {
    const store = useChatStore.getState();
    const slotId = store.createSlot(null);
    store.updateSlot(slotId, { isTemp: true, isStreaming: true });
    store.addPendingConversation(slotId);
    useChatStore.getState().connectNewConversation(slotId, id, `Chat ${id}`);
    return slotId;
  }

  const pages = (owned: string[], shared: string[] = []) =>
    fetchConversations.mockImplementation(async (_page, _limit, options: { source: string }) => ({
      conversations: (options.source === 'owned' ? owned : shared).map(row),
      source: options.source,
      pagination: PAGINATION,
    }));
  const owned = () => useChatStore.getState().conversations.map((c) => c.id);

  it('keeps its row when both lists are read again', async () => {
    pages(['old']);
    await loadSidebarConversations();
    answering('first');
    answering('second');

    await loadSidebarConversations({ again: true });

    expect(owned()).toEqual(['second', 'first', 'old']);
  });

  it('keeps its row when Your chats alone is read again', async () => {
    pages(['old'], ['theirs']);
    await loadSidebarConversations();
    answering('first');

    await refreshSidebarList('owned');

    expect(owned()).toEqual(['first', 'old']);
    expect(useChatStore.getState().sharedConversations.map((c) => c.id)).toEqual(['theirs']);
  });

  it('lists it once, taking the server row when the read holds it', async () => {
    answering('first');
    pages(['first', 'old']);

    await loadSidebarConversations();

    expect(owned()).toEqual(['first', 'old']);
  });

  it('keeps its place when the read was made before its new question, with what else the row says', async () => {
    const at = (id: string, lastActivityAt: number, title = id) => ({ ...(row(id) as object), lastActivityAt, title });
    const list = (rows: unknown[]) =>
      fetchConversations.mockImplementation(async (_page, _limit, { source }: { source: string }) => ({
        conversations: source === 'owned' ? rows : [],
        source,
        pagination: PAGINATION,
      }));
    list([at('new', 2000), at('old', 1000)]);
    await loadSidebarConversations();
    const store = useChatStore.getState();
    store.updateSlot(store.createSlot('old'), { isStreaming: true });
    store.moveConversationToTop('old', { lastActivityAt: 3000 });

    list([at('new', 2000), at('old', 1000, 'renamed')]);
    await loadSidebarConversations({ again: true });

    expect(owned()).toEqual(['old', 'new']);
    expect(useChatStore.getState().conversations[0]).toMatchObject({ title: 'renamed', lastActivityAt: 3000 });
  });

  it('leaves it in Shared chats alone once the server lists it there', async () => {
    pages(['old']);
    await loadSidebarConversations();
    answering('first');
    pages(['old'], ['first']);

    await loadSidebarConversations({ again: true });
    expect(owned()).toEqual(['old']);

    await refreshSidebarList('owned');
    expect(owned()).toEqual(['old']);
    expect(useChatStore.getState().sharedConversations.map((c) => c.id)).toEqual(['first']);
  });

  it('lets the row go when its first answer failed, as the server no longer lists it', async () => {
    useChatStore.getState().updateSlot(answering('first'), { isStreaming: false });
    pages(['old']);

    await loadSidebarConversations();

    expect(owned()).toEqual(['old']);
  });

  it('lets the row go once nothing here is answering it', async () => {
    const slotId = answering('first');
    useChatStore.getState().updateSlot(slotId, { isTemp: false, isStreaming: false });
    pages(['old']);

    await loadSidebarConversations();

    expect(owned()).toEqual(['old']);
  });

  it("does not carry it into the next session's lists", async () => {
    pages(['old']);
    await loadSidebarConversations();
    answering('first');

    act(() => clearSessionCache());
    pages(['theirs']);
    await loadSidebarConversations();

    expect(owned()).toEqual(['theirs']);
  });
});
