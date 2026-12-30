/**
 * The project workspace's composer takes what the active chat slots add to it (`chatSlots.useProjectComposer`):
 * something drawn above the box, and fields the question carries to the chat page with its text. The default adds
 * nothing, so the hand-off is the composer's own.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { cleanup, render, screen, waitFor } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

const routerPush = vi.fn();
vi.mock('next/navigation', () => ({
  useRouter: () => ({ push: routerPush, replace: vi.fn() }),
  usePathname: () => '/projects',
  useSearchParams: () => new URLSearchParams(),
}));

type OnSend = (message: string, attachments?: unknown, nodes?: unknown, extra?: unknown) => unknown;
const composer = vi.hoisted(() => ({ onSend: null as OnSend | null }));
vi.mock('@/chat/components/chat-input', () => ({
  ChatInput: ({ onSend }: { onSend: OnSend }) => {
    composer.onSend = onSend;
    return <div data-testid="composer" />;
  },
}));
vi.mock('@/chat/project-api', async (importActual) => ({
  ...(await importActual<typeof import('@/chat/project-api')>()),
  ProjectApi: {
    get: vi.fn().mockResolvedValue({ id: 'p1', name: 'Launch', role: 'owner', instructions: '', tools: [] }),
    listConversations: vi.fn().mockResolvedValue({ pagination: { totalCount: 0 } }),
  },
}));
vi.mock('@/chat/hooks/use-project-scope-hydration', () => ({ useProjectScopeHydration: () => {} }));
vi.mock('@/chat/utils/fetch-models-for-context', () => ({ fetchModelsForContext: () => Promise.resolve() }));
vi.mock('@/app/components/share', () => ({ ShareSidebar: () => null }));
vi.mock('../settings-panel', () => ({ ProjectSettingsPanel: () => null }));
vi.mock('../chat-defaults-card', () => ({ ChatDefaultsCard: () => null }));
vi.mock('../about-card', () => ({ AboutCard: () => null }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false, useIsBelowDesktop: () => false }));

/** What the slots add; `null` keeps the real (default) slots. */
const added = vi.hoisted(() => ({
  composer: null as null | { accessories: unknown; sendExtra: () => Record<string, unknown> | undefined },
  projectIds: [] as string[],
}));
vi.mock('@/config', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/config')>();
  return {
    ...real,
    chatSlots: {
      ...real.chatSlots,
      useProjectComposer: (projectId: string) => {
        added.projectIds.push(projectId);
        return added.composer ?? real.chatSlots.useProjectComposer(projectId);
      },
    },
  };
});

import { ProjectWorkspaceRedesigned } from '../project-workspace-redesigned';
import { defaultChatSlots } from '@/chat/chat-extension';
import { usePendingChatStore } from '@/lib/store/pending-chat-store';

function renderWorkspace() {
  render(
    <Theme>
      <ProjectWorkspaceRedesigned projectId="p1" />
    </Theme>,
  );
}

beforeEach(() => {
  usePendingChatStore.setState({ pending: null });
  composer.onSend = null;
  added.composer = null;
  added.projectIds = [];
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe('the project workspace composer and the chat slots', () => {
  it('by default adds nothing: no accessory, and the question carries only what the composer sent', async () => {
    expect(defaultChatSlots.useProjectComposer('p1').accessories).toBeNull();
    expect(defaultChatSlots.useProjectComposer('p1').sendExtra()).toBeUndefined();

    renderWorkspace();
    await screen.findByTestId('composer');
    expect(added.projectIds).toContain('p1');
    composer.onSend!('what changed?', undefined, undefined, { mentions: [] });

    await waitFor(() => expect(routerPush).toHaveBeenCalledWith('/chat/?projectId=p1'));
    expect(usePendingChatStore.getState().pending?.extra).toEqual({ mentions: [] });
  });

  it("draws the slots' accessory above the box and hands their fields to the chat page with the question", async () => {
    added.composer = {
      accessories: <div data-testid="composer-accessory" />,
      sendExtra: () => ({ choice: 'mine' }),
    };
    renderWorkspace();
    const box = await screen.findByTestId('composer');
    const accessory = screen.getByTestId('composer-accessory');
    // Above the box: it comes first in the document.
    expect(accessory.compareDocumentPosition(box) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();

    composer.onSend!('what changed?', undefined, undefined, { mentions: [{ type: 'agent', id: 'a1' }] });

    await waitFor(() => expect(routerPush).toHaveBeenCalledWith('/chat/?projectId=p1'));
    expect(usePendingChatStore.getState().pending).toMatchObject({
      message: 'what changed?',
      extra: { mentions: [{ type: 'agent', id: 'a1' }], choice: 'mine' },
    });
  });

  it('a question sent with no fields of its own still takes the slots\' fields', async () => {
    added.composer = { accessories: null, sendExtra: () => ({ choice: 'mine' }) };
    renderWorkspace();
    await screen.findByTestId('composer');
    composer.onSend!('what changed?');
    await waitFor(() => expect(routerPush).toHaveBeenCalled());
    expect(usePendingChatStore.getState().pending?.extra).toEqual({ choice: 'mine' });
  });
});
