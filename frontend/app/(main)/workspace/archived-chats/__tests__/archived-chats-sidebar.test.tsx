/**
 * The archive shelf's row menu: Restore for every chat, Permanently delete only for chats the user
 * owns, and the menu reachable from the keyboard without selecting the row.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { Conversation } from '../types';
import { useToastStore } from '@/lib/store/toast-store';
import { refusal } from '../../__tests__/refusal';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/config', () => ({ chatExtension: { formatConversationTitle: (title: string | undefined) => title } }));
const api = vi.hoisted(() => ({ restoreConversation: vi.fn() }));
vi.mock('../api', () => ({ ArchivedChatsApi: api }));

import { ArchivedChatsSidebar } from '../components/archived-chats-sidebar';

const chat = (id: string, title: string, isOwner: boolean) => ({ id, title, isOwner }) as Conversation;

const onSelect = vi.fn();

function renderShelf() {
  return renderInTheme(
    <ArchivedChatsSidebar
      conversations={[chat('c-mine', 'My plan', true), chat('c-shared', 'Shared plan', false)]}
      agentGroups={[]}
      isLoading={false}
      isLoadingAgentGroups={false}
      selectedConversationId={null}
      selectedAgentKey={null}
      onSelect={onSelect}
      onSearchClick={() => {}}
      onLoadMoreForAgent={() => {}}
      assistantChatsTotalCount={2}
      assistantChatsHasMore={false}
      isLoadingMoreAssistantChats={false}
      onLoadMoreAssistantChats={() => {}}
      agentGroupsTotalCount={0}
      agentGroupsHasMore={false}
      isLoadingMoreAgentGroups={false}
      onLoadMoreAgentGroups={() => {}}
      onRestored={() => {}}
      onDeleted={() => {}}
    />,
  );
}

const row = (title: string) => screen.getByText(title).closest('[role="button"]') as HTMLElement;

/** Hovers the row and opens its menu with the keyboard; returns the entries it offers. */
async function menuEntries(title: string): Promise<string[]> {
  fireEvent.mouseEnter(row(title));
  fireEvent.keyDown(screen.getByRole('button', { name: 'More options' }), { key: 'Enter' });
  return (await screen.findAllByRole('menuitem')).map((item) => item.textContent ?? '');
}

beforeEach(() => {
  installBrowserShims();
  // A mouse: the row menu waits for hover or focus (on touch it is always there).
  vi.spyOn(window, 'matchMedia').mockImplementation(
    (query: string) =>
      ({ matches: query === '(hover: hover) and (pointer: fine)', media: query, addEventListener() {}, removeEventListener() {} }) as unknown as MediaQueryList,
  );
});

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  vi.restoreAllMocks();
});

describe('the archive shelf row menu', () => {
  it('offers Permanently delete on a chat the user owns', async () => {
    renderShelf();
    expect(await menuEntries('My plan')).toEqual(['Restore', 'Permanently delete']);
  });

  it('offers only Restore on a chat someone else owns', async () => {
    renderShelf();
    expect(await menuEntries('Shared plan')).toEqual(['Restore']);
  });

  it('shows on keyboard focus and opens without selecting the row', async () => {
    renderShelf();

    act(() => row('My plan').focus());
    const trigger = screen.getByRole('button', { name: 'More options' });
    act(() => trigger.focus());
    fireEvent.keyDown(trigger, { key: 'Enter' });

    expect(await screen.findAllByRole('menuitem')).toHaveLength(2);
    expect(onSelect).not.toHaveBeenCalled();
  });
});

describe('the archive shelf: a refused restore', () => {
  it("says why under the shelf's title, in one toast", async () => {
    useToastStore.getState().clearAll();
    api.restoreConversation.mockRejectedValue(refusal(409, 'A chat with this title is already in your list'));
    renderShelf();
    await menuEntries('My plan');
    fireEvent.click(screen.getByRole('menuitem', { name: 'Restore' }));

    await waitFor(() =>
      expect(
        useToastStore
          .getState()
          .toasts.filter((t) => !t.isExiting)
          .map((t) => [t.variant, t.title, t.description]),
      ).toEqual([['error', 'Failed to restore chat', 'A chat with this title is already in your list. Reference: req-e9e']]),
    );
  });
});
