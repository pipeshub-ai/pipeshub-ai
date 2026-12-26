/**
 * Moving a chat keeps its sharing with the project it is in, so the new project's people may get to read it. The
 * dialog says who will, before Save.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useChatStore } from '@/chat/store';
import type { ProjectSummary } from '@/chat/project-types';

const fetchConversation = vi.hoisted(() => vi.fn());
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/chat/api', () => ({ ChatApi: { fetchConversation } }));
vi.mock('@/chat/project-api', () => ({ ProjectApi: { list: vi.fn(() => new Promise(() => {})) } }));

import { MoveToProjectDialog } from '../move-to-project-dialog';

const OPENS = 'Everyone who can open Hiring will be able to read this chat.';
const STAYS_PRIVATE = "This chat stays private. People in Hiring can read it only if you've shared it with them.";

const onConfirm = vi.fn(async () => {});
const chatIs = (conversation: { projectId?: string; projectVisibility?: 'private' | 'project' }) =>
  fetchConversation.mockResolvedValue({ conversation });
const save = () => screen.getByRole<HTMLButtonElement>('button', { name: 'Save' });
const pick = (name: string) => fireEvent.click(screen.getByRole('radio', { name }));

function renderDialog(currentProjectId: string | null = 'p1') {
  renderInTheme(
    <MoveToProjectDialog open onOpenChange={vi.fn()} conversationId="c1" currentProjectId={currentProjectId} onConfirm={onConfirm} />,
  );
}

beforeEach(() => {
  installBrowserShims();
  vi.clearAllMocks();
  useChatStore.setState({
    projects: [
      { _id: 'p1', name: 'Launch', visibility: 'private' },
      { _id: 'p2', name: 'Hiring', visibility: 'private' },
      { _id: 'p3', name: 'Handbook', visibility: 'org' },
    ] as ProjectSummary[],
  });
});

afterEach(cleanup);

describe('Move to project: who will be able to read the chat', () => {
  it("says the new project's people will read a chat its current project can read", async () => {
    chatIs({ projectId: 'p1', projectVisibility: 'project' });
    renderDialog();
    pick('Hiring');

    expect(await screen.findByText(OPENS)).toBeTruthy();
    expect(onConfirm).not.toHaveBeenCalled();
    fireEvent.click(save());
    expect(onConfirm).toHaveBeenCalledWith('p2');
    await act(async () => {});
  });

  it('says so of the whole organization when all of it can open the new project', async () => {
    chatIs({ projectId: 'p1', projectVisibility: 'project' });
    renderDialog();
    pick('Handbook');
    expect(
      await screen.findByText('Anyone in your organization can open Handbook, so everyone will be able to read this chat.'),
    ).toBeTruthy();
  });

  it.each([
    ['a private chat', { projectId: 'p1', projectVisibility: 'private' as const }, 'p1'],
    ['a project chat with no setting of its own', { projectId: 'p1' }, 'p1'],
    ['a chat in no project', {}, null],
  ])('gives no warning for %s and says it stays private', async (_name, chat, current) => {
    chatIs(chat);
    renderDialog(current);
    pick('Hiring');
    expect(await screen.findByText(STAYS_PRIVATE)).toBeTruthy();
    expect(screen.queryByText(OPENS)).toBeNull();
    expect(save().disabled).toBe(false);
  });

  it('holds Save until it knows', async () => {
    let answer: (value: unknown) => void = () => {};
    fetchConversation.mockReturnValue(new Promise((resolve) => { answer = resolve; }));
    renderDialog();
    pick('Hiring');
    expect(screen.getByText('Checking who can read this chat…')).toBeTruthy();
    expect(save().disabled).toBe(true);

    await act(async () => answer({ conversation: { projectId: 'p1', projectVisibility: 'project' } }));
    expect(screen.getByText(OPENS)).toBeTruthy();
    expect(save().disabled).toBe(false);
  });

  it('says it could not check, and what may follow, instead of calling the chat private', async () => {
    fetchConversation.mockRejectedValue(new Error('down'));
    renderDialog();
    pick('Hiring');
    expect((await screen.findByText(/^Couldn't check who can read this chat\./)).textContent).toContain(
      'everyone who can open Hiring will be able to as well',
    );
    expect(screen.queryByText(STAYS_PRIVATE)).toBeNull();
  });

  it('says nothing while the chat would stay where it is, or go to no project', async () => {
    chatIs({ projectId: 'p1', projectVisibility: 'project' });
    renderDialog();
    await act(async () => {});
    expect(screen.queryByRole('status')).toBeNull();
    pick('No project');
    expect(screen.queryByRole('status')).toBeNull();
  });
});
