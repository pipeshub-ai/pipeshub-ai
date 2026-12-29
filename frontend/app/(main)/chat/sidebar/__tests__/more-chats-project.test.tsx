/**
 * The More chats panel a project's rail opens: that section of the project's chats, read from the project's own list,
 * its rows opening in the project (an agent chat with its agent), page after page as it scrolls, kept in the chat store
 * like the main panel's rows, and with no search, which the project's list does not offer. The main rail's panel keeps
 * its search and its own list.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { ProjectConversationRow } from '@/chat/project-api';
import type { Conversation } from '@/chat/types';

installMemoryStorage();

const router = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn(), back: vi.fn(), prefetch: vi.fn() }));
vi.mock('next/navigation', () => ({
  useRouter: () => router,
  useSearchParams: () => new URLSearchParams(),
  usePathname: () => '/chat/',
}));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/chat/utils/current-user-id', () => ({ getCurrentUserId: () => 'u-me' }));

const api = vi.hoisted(() => ({ fetchConversations: vi.fn(), listConversations: vi.fn() }));
vi.mock('@/chat/api', () => ({ ChatApi: { fetchConversations: api.fetchConversations } }));
vi.mock('@/chat/project-api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/project-api')>()),
  ProjectApi: { listConversations: api.listConversations },
}));

const { useChatStore } = await import('@/chat/store');
const { useFeatureFlagsStore } = await import('@/lib/store/feature-flags-store');
const { MoreChatsSidebar } = await import('../more-chats-sidebar');
const { ErrorType, isGoneError } = await import('@/lib/api/api-error');

const initialState = useChatStore.getState();
const PROJECT = 'p-launch';

function row(id: string, over: Partial<ProjectConversationRow> = {}): ProjectConversationRow {
  return {
    _id: id,
    title: `Chat ${id}`,
    sessionType: 'chat',
    userId: 'u-me',
    initiator: 'u-me',
    isShared: false,
    isArchived: false,
    status: 'Complete',
    lastActivityAt: 1000,
    projectVisibility: 'private',
    createdAt: '2026-01-01T00:00:00.000Z',
    updatedAt: '2026-01-01T00:00:00.000Z',
    ...over,
  };
}

/** A page of the project's list, as its route answers. */
const projectPage = (rows: ProjectConversationRow[], page = 1, totalPages = 1) => ({
  conversations: rows,
  pagination: { page, limit: 20, totalCount: rows.length, totalPages },
});

/** A stand-in for the browser's observer: the test says when the sentinel comes into range. */
const observers: Array<{ fire: () => void; live: boolean }> = [];
class FakeIntersectionObserver {
  private entry: { live: boolean; fire: () => void };
  constructor(callback: IntersectionObserverCallback) {
    this.entry = {
      live: true,
      fire: () => callback([{ isIntersecting: true } as IntersectionObserverEntry], this as unknown as IntersectionObserver),
    };
    observers.push(this.entry);
  }
  observe() {}
  unobserve() {}
  disconnect() {
    this.entry.live = false;
  }
}
const fireInRange = () => act(() => observers.filter((o) => o.live).at(-1)?.fire());

const links = () => within(screen.getByTestId('more')).queryAllByRole('link');
const titles = () => links().map((a) => (a.textContent ?? '').trim());

const onBack = vi.fn();
const renderMore = (sectionType: 'your' | 'shared', projectId?: string) => {
  useChatStore.getState().toggleMoreChatsPanel(sectionType, projectId);
  return renderInTheme(
    <div data-testid="more">
      <MoreChatsSidebar sectionType={sectionType} projectId={projectId} onBack={onBack} />
    </div>,
  );
};

beforeEach(() => {
  installBrowserShims();
  observers.length = 0;
  vi.stubGlobal('IntersectionObserver', FakeIntersectionObserver);
  api.fetchConversations.mockReset();
  api.listConversations.mockReset();
  router.push.mockReset();
  onBack.mockReset();
  useChatStore.setState({ ...initialState });
  useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never);
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("a project's More chats", () => {
  it("lists Your chats from the project's own section, its rows opening in the project, with no search", async () => {
    api.listConversations.mockResolvedValue(projectPage([row('a'), row('b')]));

    renderMore('your', PROJECT);

    await waitFor(() => expect(titles()).toEqual(['Chat a', 'Chat b']));
    expect(api.listConversations).toHaveBeenCalledTimes(1);
    expect(api.listConversations).toHaveBeenCalledWith(PROJECT, { page: 1, limit: 20, section: 'own' }, { suppressErrorToast: isGoneError });
    expect(api.fetchConversations).not.toHaveBeenCalled();
    expect(links().map((a) => a.getAttribute('href'))).toEqual([
      `/chat?projectId=${PROJECT}&conversationId=a`,
      `/chat?projectId=${PROJECT}&conversationId=b`,
    ]);
    expect(screen.queryByRole('textbox')).toBeNull();
  });

  it("lists the shared section from the project's shared list, an agent chat in it opening with its agent", async () => {
    api.listConversations.mockResolvedValue(
      projectPage([row('g', { isShared: true }), row('ag', { sessionType: 'agent', agentKey: 'agent-1', isShared: true })]),
    );

    renderMore('shared', PROJECT);

    await waitFor(() => expect(titles()).toEqual(['Chat g', 'Chat ag']));
    expect(api.listConversations).toHaveBeenCalledWith(PROJECT, { page: 1, limit: 20, section: 'shared' }, { suppressErrorToast: isGoneError });
    expect(links().map((a) => a.getAttribute('href'))).toEqual([
      `/chat?projectId=${PROJECT}&conversationId=g`,
      '/chat?agentId=agent-1&conversationId=ag',
    ]);
  });

  it('loads the next page as the list scrolls, without the global error toast, and lists each chat once', async () => {
    api.listConversations.mockImplementation((_p: string, { page }: { page: number }) =>
      Promise.resolve(page === 1 ? projectPage([row('a'), row('b')], 1, 2) : projectPage([row('b'), row('c')], 2, 2)),
    );
    renderMore('your', PROJECT);
    await waitFor(() => expect(titles()).toEqual(['Chat a', 'Chat b']));

    await fireInRange();

    await waitFor(() => expect(titles()).toEqual(['Chat a', 'Chat b', 'Chat c']));
    expect(api.listConversations).toHaveBeenLastCalledWith(
      PROJECT,
      { page: 2, limit: 20, section: 'own' },
      { suppressErrorToast: true },
    );
    // The last page is in: no further request however the list scrolls.
    await fireInRange();
    expect(api.listConversations).toHaveBeenCalledTimes(2);
  });

  it('opens a picked chat in its project and closes the panel', async () => {
    api.listConversations.mockResolvedValue(projectPage([row('a'), row('b')]));
    renderMore('your', PROJECT);
    await waitFor(() => expect(titles()).toEqual(['Chat a', 'Chat b']));

    fireEvent.click(links()[1]);

    expect(router.push).toHaveBeenCalledWith(`/chat/?projectId=${PROJECT}&conversationId=b`);
    expect(onBack).toHaveBeenCalledTimes(1);
  });

  it('keeps its rows in the chat store, so a rename made anywhere reaches them', async () => {
    api.listConversations.mockResolvedValue(projectPage([row('a'), row('b')]));
    renderMore('your', PROJECT);
    await waitFor(() => expect(titles()).toEqual(['Chat a', 'Chat b']));

    act(() => useChatStore.getState().renameConversation('b', 'Launch checklist'));

    expect(titles()).toEqual(['Chat a', 'Launch checklist']);
  });

  it("never adds a project chat to the main rail's lists, even when it is pinned from the panel", async () => {
    api.listConversations.mockResolvedValue(projectPage([row('a')]));
    renderMore('your', PROJECT);
    await waitFor(() => expect(titles()).toEqual(['Chat a']));

    act(() => {
      useChatStore.getState().setConversationPinned('a', true);
    });

    expect(useChatStore.getState().conversations).toEqual([]);
    expect(useChatStore.getState().sharedConversations).toEqual([]);
  });
});

describe("a project's More chats for a project that is gone or no longer the person's", () => {
  const refusal = (statusCode: 403 | 404) => ({
    type: statusCode === 404 ? ErrorType.NOT_FOUND : ErrorType.AUTHORIZATION_ERROR,
    message: 'no',
    statusCode,
  });

  it.each([403, 404] as const)('a first page answering %i is quiet and says the project is not available', async (status) => {
    api.listConversations.mockRejectedValue(refusal(status));

    renderMore('your', PROJECT);

    expect(await screen.findByText("This project isn't available to you")).toBeTruthy();
    expect(screen.queryByText('No chats yet')).toBeNull();
    const [, , options] = api.listConversations.mock.calls[0];
    expect(options.suppressErrorToast(refusal(status))).toBe(true);
    expect(options.suppressErrorToast({ type: ErrorType.SERVER_ERROR, message: 'x', statusCode: 500 })).toBe(false);
  });

  it('is asked again when the panel is shown again, and lists the chats once it answers', async () => {
    api.listConversations.mockRejectedValueOnce(refusal(403)).mockResolvedValue(projectPage([row('a')]));
    const first = renderMore('your', PROJECT);
    expect(await screen.findByText("This project isn't available to you")).toBeTruthy();
    first.unmount();

    renderInTheme(
      <div data-testid="more">
        <MoreChatsSidebar sectionType="your" projectId={PROJECT} onBack={onBack} />
      </div>,
    );

    await waitFor(() => expect(titles()).toEqual(['Chat a']));
    expect(screen.queryByText("This project isn't available to you")).toBeNull();
  });

  it('any other failure of the first page is not read as the project being gone', async () => {
    api.listConversations.mockRejectedValue({ type: ErrorType.SERVER_ERROR, message: 'x', statusCode: 500 });

    renderMore('your', PROJECT);

    expect(await screen.findByText('Failed to load')).toBeTruthy();
    expect(screen.queryByText("This project isn't available to you")).toBeNull();

    api.listConversations.mockClear();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await waitFor(() => expect(api.listConversations).toHaveBeenCalled());
  });
});

describe("the main rail's More chats, beside a project's", () => {
  const chat = (id: string): Conversation => ({
    id,
    title: `Chat ${id}`,
    createdAt: '2026-01-01T00:00:00.000Z',
    updatedAt: '2026-01-01T00:00:00.000Z',
    isShared: false,
    sharedWith: [],
    lastActivityAt: 1000,
    isOwner: true,
  });

  it('keeps its search and its own list', async () => {
    api.fetchConversations.mockResolvedValue({
      conversations: [chat('m')],
      pagination: { page: 1, limit: 20, totalCount: 1, totalPages: 1, hasNextPage: false, hasPrevPage: false },
    });

    renderMore('your');

    await waitFor(() => expect(titles()).toEqual(['Chat m']));
    expect(api.fetchConversations).toHaveBeenCalledWith(1, 20, { source: 'owned', search: undefined, excludeProjectChats: true });
    expect(api.listConversations).not.toHaveBeenCalled();
    expect(screen.getByRole('textbox')).toBeTruthy();
    expect(links()[0].getAttribute('href')).toBe('/chat?conversationId=m');
  });

  it("opens and closes per rail: a project's More and the main one are two panels", () => {
    const store = useChatStore.getState();
    store.toggleMoreChatsPanel('your', PROJECT);
    expect(useChatStore.getState()).toMatchObject({ isMoreChatsPanelOpen: true, moreChatsProjectId: PROJECT });

    // The main rail's Your chats is another list: it opens in its place rather than closing it.
    useChatStore.getState().toggleMoreChatsPanel('your');
    expect(useChatStore.getState()).toMatchObject({ isMoreChatsPanelOpen: true, moreChatsSectionType: 'your', moreChatsProjectId: null });

    useChatStore.getState().toggleMoreChatsPanel('your');
    expect(useChatStore.getState()).toMatchObject({ isMoreChatsPanelOpen: false, moreChatsProjectId: null });
  });
});
