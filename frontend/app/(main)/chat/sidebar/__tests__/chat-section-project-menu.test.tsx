import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';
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

const { ChatSectionElement } = await import('../chat-section-element');

function chat(overrides: Partial<Conversation> = {}): Conversation {
  return {
    id: 'conv-1',
    title: 'Quarterly plan',
    createdAt: '2026-01-01T00:00:00.000Z',
    updatedAt: '2026-01-01T00:00:00.000Z',
    isShared: false,
    sharedWith: [],
    lastActivityAt: 1000,
    isOwner: true,
    ...overrides,
  };
}

/** The names of the row menu's items, read with the menu open. */
async function menuItems(conversation: Conversation, agentId?: string): Promise<string[]> {
  renderInTheme(<ChatSectionElement conversation={conversation} isActive={false} onClick={vi.fn()} agentId={agentId} />);
  const row = screen.getByRole('link', { name: /^Quarterly plan/ }).parentElement as HTMLElement;
  fireEvent.mouseEnter(row);
  const trigger = within(row).getByRole('button');
  await act(async () => {
    trigger.focus();
    trigger.dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true }));
  });
  return screen.getAllByRole('menuitem').map((item) => item.textContent?.trim() ?? '');
}

const initialFlags = useFeatureFlagsStore.getState();

beforeEach(() => {
  installBrowserShims();
  useFeatureFlagsStore.setState({ flags: { ENABLE_PROJECTS: true } } as never);
});

afterEach(() => {
  cleanup();
  useFeatureFlagsStore.setState(initialFlags, true);
});

describe('Move to project in a chat row menu', () => {
  it('is offered on a plain chat', async () => {
    const items = await menuItems(chat());
    // The menu is open and Projects is on.
    expect(items).toContain('Rename');
    expect(items).toContain('Move to project');
  });

  it('is not offered on an agent chat in its agent’s sidebar: agent chats never go in a project', async () => {
    const items = await menuItems(chat(), 'agent-7');
    expect(items).toContain('Rename');
    expect(items).not.toContain('Move to project');
  });

  it('is not offered on an agent chat in the global list', async () => {
    const items = await menuItems(chat({ agentKey: 'agent-7' }));
    expect(items).toContain('Rename');
    expect(items).not.toContain('Move to project');
  });

  it('still offers Remove from project on an agent chat left in a project, so it can be taken out', async () => {
    const items = await menuItems(chat({ agentKey: 'agent-7', projectId: 'project-1' }));
    expect(items).toContain('Remove from project');
    expect(items).not.toContain('Move to project');
  });
});
