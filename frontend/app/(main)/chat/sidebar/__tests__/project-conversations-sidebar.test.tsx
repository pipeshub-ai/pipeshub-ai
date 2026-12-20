import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const h = vi.hoisted(() => ({
  t: (key: string) => key,
  get: vi.fn(),
  listConversations: vi.fn(),
  remove: vi.fn(),
}));

vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
  usePathname: () => '/projects',
  useSearchParams: () => new URLSearchParams('projectId=p1'),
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
  const { defaultChatExtension, defaultChatSlots } = await vi.importActual<
    typeof import('@/app/(main)/chat/chat-extension')
  >('@/app/(main)/chat/chat-extension');
  const { useAuthStore } = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  return { ChatSidebarFooter: () => null, chatExtension: defaultChatExtension, chatSlots: defaultChatSlots, useAuthStore };
});
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));
vi.mock('@/lib/navigation', () => ({
  Link: ({ children }: { children: React.ReactNode }) => <a>{children}</a>,
}));
vi.mock('../header', () => ({ ChatSidebarHeader: () => null }));
vi.mock('../sidebar-item', () => ({ SidebarItem: ({ label }: { label: React.ReactNode }) => <span>{label}</span> }));
vi.mock('../chat-section-element', () => ({
  ChatSectionElement: ({ conversation }: { conversation: { title: string } }) => <span>{conversation.title}</span>,
  ChatItemSkeleton: () => null,
  GeneratingTitleItem: () => null,
}));
// Not built on the real module: loading it inside this mock evaluates the modules that import it before the mock is
// in place, and they keep the real `ProjectApi`.
vi.mock('@/chat/project-api', async () => {
  const { SWR_NS } = await vi.importActual<typeof import('@/lib/api/swr-cache')>('@/lib/api/swr-cache');
  return {
    ProjectApi: { get: h.get, listConversations: h.listConversations },
    projectDetailKey: (projectId: string) => [SWR_NS.projectDetails, projectId] as const,
  };
});

import { clearSessionCache } from '@/lib/api/session-cache';
import { writeSwrKey } from '@/lib/api/swr-cache';
import { projectDetailKey } from '@/chat/project-api';
import { useUserStore, type UserProfile } from '@/lib/store/user-store';
import { useChatStore } from '@/chat/store';
import { ErrorType } from '@/lib/api/api-error';
import { ProjectConversationsSidebar } from '../project-conversations-sidebar';

const renderSidebar = () => render(<Theme><ProjectConversationsSidebar projectId="p1" /></Theme>);

beforeEach(() => {
  vi.clearAllMocks();
  clearSessionCache();
  useUserStore.setState({ profile: { userId: 'u1' } as UserProfile });
  h.get.mockResolvedValue({ _id: 'p1', name: 'Launch plan', color: '#f00' });
  h.listConversations.mockResolvedValue({ conversations: [], pagination: { totalCount: 0 } });
});

afterEach(() => cleanup());

describe('project sidebar', () => {
  it('shows the project name from the shared project read', async () => {
    renderSidebar();

    expect(await screen.findByText('Launch plan')).toBeTruthy();
    expect(h.get).toHaveBeenCalledTimes(1);
  });

  it('shows "Failed to load" when the project cannot be loaded', async () => {
    h.get.mockRejectedValue(new Error('network'));

    renderSidebar();

    expect(await screen.findByText('chat.failedToLoad')).toBeTruthy();
  });

  it('shows no "Failed to load" for a project just deleted or left in this tab', async () => {
    renderSidebar();
    expect(await screen.findByText('Launch plan')).toBeTruthy();
    await waitFor(() => expect(screen.getByText('chat.projects.noChats')).toBeTruthy());

    // What ProjectApi.remove and ProjectApi.leave write, while the page moves away.
    act(() => writeSwrKey(projectDetailKey('p1'), null));

    await waitFor(() => expect(screen.queryByText('Launch plan')).toBeNull());
    expect(screen.queryByText('chat.failedToLoad')).toBeNull();
  });

  const gone = (statusCode: 403 | 404) => ({ type: statusCode === 404 ? ErrorType.NOT_FOUND : ErrorType.AUTHORIZATION_ERROR, message: 'no', statusCode });

  it.each([403, 404] as const)(
    'a project the person cannot open (%i) is one calm line: no name, no "…", no New chat, no red "Failed to load"',
    async (statusCode) => {
      h.get.mockRejectedValue(gone(statusCode));
      h.listConversations.mockRejectedValue(gone(statusCode));
      renderSidebar();

      expect(await screen.findByText('chat.projects.unavailable')).toBeTruthy();
      expect(screen.queryByText('chat.failedToLoad')).toBeNull();
      expect(screen.queryByText('…')).toBeNull();
      expect(screen.queryByText('chat.projects.newChatInProject')).toBeNull();
      expect(screen.getByText('chat.projects.backToProjects')).toBeTruthy();
    },
  );

  it('a project deleted while someone watches: the next read of its chats says it is gone, and the rail drops it', async () => {
    h.listConversations.mockResolvedValue({
      conversations: [{ _id: 'c1', title: 'Kickoff', sessionType: 'chat', userId: 'u1', initiator: 'u1', isShared: false, status: 'Complete', lastActivityAt: Date.now(), projectVisibility: 'private' }],
      pagination: { totalCount: 1, totalPages: 1 },
    });
    // The rail keeps the last project's rows between renders: a bump makes this one read them again.
    act(() => useChatStore.getState().bumpConversationsVersion());
    renderSidebar();
    expect(await screen.findByText('Kickoff')).toBeTruthy();
    expect(screen.getByText('Launch plan')).toBeTruthy();

    // The delete notice bumps the projects version; the rail reads its chats again and the project is gone.
    h.listConversations.mockRejectedValue(gone(404));
    act(() => useChatStore.getState().bumpProjectsVersion());

    expect(await screen.findByText('chat.projects.unavailable')).toBeTruthy();
    expect(screen.queryByText('Launch plan')).toBeNull();
    expect(screen.queryByText('Kickoff')).toBeNull();
    expect(screen.queryByText('chat.projects.newChatInProject')).toBeNull();
    expect(screen.queryByText('chat.failedToLoad')).toBeNull();
  });
});
