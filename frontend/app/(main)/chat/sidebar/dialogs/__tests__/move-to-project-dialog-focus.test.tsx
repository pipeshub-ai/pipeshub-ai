/**
 * The Move dialog opens from a chat row's ⋯ menu. When it closes, focus goes back to that ⋯ trigger,
 * not to the page body, so a keyboard user carries on from the row they were on.
 */
import React, { useState } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useChatStore } from '@/chat/store';
import type { ProjectSummary } from '@/chat/project-types';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/chat/api', () => ({ ChatApi: { fetchConversation: vi.fn(() => new Promise(() => {})) } }));
vi.mock('@/chat/project-api', () => ({ ProjectApi: { list: vi.fn(() => new Promise(() => {})) } }));

import { ChatItemMenu } from '../../chat-item-menu';
import { MoveToProjectDialog } from '../move-to-project-dialog';

/** The row's menu and its Move dialog, wired as the sidebar row wires them. */
function Row({ onConfirm = vi.fn(async () => {}) }: { onConfirm?: (projectId: string | null) => Promise<void> }) {
  const [moveOpen, setMoveOpen] = useState(false);
  return (
    <>
      <ChatItemMenu
        title="Q3 plan"
        isParentHovered
        onRename={() => {}}
        onArchive={() => {}}
        onDelete={() => {}}
        onMoveToProject={() => setMoveOpen(true)}
      />
      <MoveToProjectDialog open={moveOpen} onOpenChange={setMoveOpen} conversationId="c1" currentProjectId={null} onConfirm={onConfirm} />
    </>
  );
}

const trigger = () => screen.getByRole('button', { name: 'Actions for Q3 plan' });

/** Opens the row menu and picks Move to project, all from the keyboard. */
async function openMoveFromMenu() {
  act(() => trigger().focus());
  fireEvent.keyDown(trigger(), { key: 'Enter' });
  const item = await screen.findByRole('menuitem', { name: 'Move to project' });
  act(() => item.focus());
  fireEvent.keyDown(item, { key: 'Enter' });
  return screen.findByRole('dialog', { name: 'Move to project' });
}

beforeEach(() => {
  installBrowserShims();
  // jsdom lays nothing out; an element in the page counts as rendered.
  vi.spyOn(Element.prototype, 'getClientRects').mockImplementation(function (this: Element) {
    return (this.isConnected ? [{}] : []) as unknown as DOMRectList;
  });
  useChatStore.setState({ projects: [{ _id: 'p1', name: 'Launch' } as ProjectSummary] });
});

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
});

describe('Move to project dialog, opened from a row menu', () => {
  it('returns focus to the row menu trigger when closed with Escape', async () => {
    renderInTheme(<Row />);
    const dialog = await openMoveFromMenu();

    fireEvent.keyDown(dialog, { key: 'Escape' });

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(trigger()));
  });

  it('returns focus to the row menu trigger when closed with Cancel', async () => {
    renderInTheme(<Row />);
    await openMoveFromMenu();

    fireEvent.click(screen.getByRole('button', { name: 'Cancel' }));

    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull());
    await waitFor(() => expect(document.activeElement).toBe(trigger()));
  });
});
