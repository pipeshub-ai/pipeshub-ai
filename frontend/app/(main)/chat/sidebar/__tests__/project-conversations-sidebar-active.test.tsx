/**
 * A chat opened inside its project (a notice's Open chat, a link the chat page moved into the project) is the active
 * row in that project's rail: the rail reads the open chat from the address.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const h = vi.hoisted(() => ({
  t: (key: string) => key,
  get: vi.fn(),
  listConversations: vi.fn(),
  search: { current: 'projectId=p1&conversationId=c2' },
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/chat/',
  useSearchParams: () => new URLSearchParams(h.search.current),
}));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: h.t, i18n: { language: 'en-US' } }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/app/components/ui/chat-star-icon', () => ({ ChatStarIcon: () => null }));
vi.mock('@/app/components/sidebar', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/components/sidebar')>()),
  SidebarBase: ({ children }: { children: React.ReactNode }) => <div>{children}</div>,
}));
vi.mock('@/config', async () => {
  const ext = await vi.importActual<typeof import('@/app/(main)/chat/chat-extension')>('@/app/(main)/chat/chat-extension');
  return { ChatSidebarFooter: () => null, chatSlots: ext.defaultChatSlots, chatExtension: ext.defaultChatExtension };
});
vi.mock('@/chat/utils/current-user-id', () => ({ getCurrentUserId: () => 'user-b' }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/lib/store/mobile-sidebar-store', () => ({
  useMobileSidebarStore: (selector: (s: { close: () => void; isOpen: boolean }) => unknown) =>
    selector({ close: vi.fn(), isOpen: false }),
}));
vi.mock('@/chat/project-api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/project-api')>()),
  ProjectApi: { get: h.get, listConversations: h.listConversations },
}));
vi.mock('../header', () => ({ ChatSidebarHeader: () => null }));
vi.mock('../sidebar-item', () => ({ SidebarItem: ({ label }: { label: React.ReactNode }) => <span>{label}</span> }));
vi.mock('../chat-section-element', () => ({
  ChatSectionElement: ({ conversation, isActive }: { conversation: { title: string }; isActive: boolean }) => (
    <a href="#" aria-current={isActive ? 'page' : undefined}>
      {conversation.title}
    </a>
  ),
  ChatItemSkeleton: () => null,
  GeneratingTitleItem: () => null,
}));

const { useChatStore } = await import('@/chat/store');
const { useUserStore } = await import('@/lib/store/user-store');
const { clearSessionCache } = await import('@/lib/api/session-cache');
const { ProjectConversationsSidebar } = await import('../project-conversations-sidebar');

const row = (id: string, owner: string) => ({
  _id: id,
  title: `Chat ${id}`,
  sessionType: 'chat',
  userId: owner,
  initiator: owner,
  isShared: owner !== 'user-b',
  isArchived: false,
  status: 'complete',
  lastActivityAt: Date.now(),
  createdAt: '2026-01-01T00:00:00.000Z',
  updatedAt: '2026-01-01T00:00:00.000Z',
});

beforeEach(() => {
  vi.clearAllMocks();
  clearSessionCache();
  useChatStore.getState().reset();
  // A rail that files rows by their owner waits for the viewer.
  useUserStore.setState({ profile: { userId: 'user-b' } } as never);
  h.get.mockResolvedValue({ _id: 'p1', name: 'Launch' });
  // c2 is someone else's chat shared with this person; c1 is their own. A rail that asks for one section at a time
  // gets that section's rows; one that asks for all gets both.
  h.listConversations.mockImplementation(async (_id: string, params?: { section?: string }) => {
    const all = [row('c1', 'user-b'), row('c2', 'user-a')];
    const conversations = params?.section === 'own' ? [all[0]] : params?.section === 'shared' ? [all[1]] : params?.section === 'project' ? [] : all;
    return { conversations, pagination: { page: 1, limit: 10, totalCount: conversations.length, totalPages: 1 } };
  });
});
afterEach(() => {
  cleanup();
  useUserStore.setState({ profile: null } as never);
});

describe('the project rail with a chat open in it', () => {
  it("marks the open chat's row active, and only that one", async () => {
    render(<Theme><ProjectConversationsSidebar projectId="p1" /></Theme>);

    const shared = await screen.findByText('Chat c2');
    await waitFor(() => expect(shared.getAttribute('aria-current')).toBe('page'));
    expect(screen.getByText('Chat c1').getAttribute('aria-current')).toBeNull();
  });
});
