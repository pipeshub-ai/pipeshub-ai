import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { nodeError, serverRefusal } from '@/lib/api/__tests__/server-refusal';

const h = vi.hoisted(() => ({
  push: vi.fn(),
  insert: vi.fn(),
  bumpProjects: vi.fn(),
  forkConversation: vi.fn(),
  forkAgentConversation: vi.fn(),
  updateSlot: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  slot: { convId: 'conv-1', threadAgentId: undefined as string | undefined, projectId: undefined as string | undefined, isOwner: true as boolean | null, isTemporaryChat: false, forks: [] as Array<{ conversationId: string; title: string; fromMessageId: string }> },
}));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: h.push }) }));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en-US' } }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-chat-speech-synthesis', () => ({
  useChatSpeechSynthesis: () => ({ isSupported: false, isSpeaking: false, speak: vi.fn(), stop: vi.fn() }),
}));
// The last answer also registers the /copy and /feedback commands (our side).
vi.mock('@/lib/store/command-store', () => ({
  useCommandStore: { getState: () => ({ dispatch: vi.fn(), register: vi.fn(), unregister: vi.fn() }) },
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: h.toastSuccess, error: h.toastError } }));
vi.mock('@/app/(main)/agents/api', () => ({ AgentsApi: { forkAgentConversation: h.forkAgentConversation } }));
vi.mock('../../../api', () => ({
  ChatApi: { forkConversation: h.forkConversation },
}));
vi.mock('../../../store', () => {
  const state = () => ({
    activeSlotId: 's1',
    slots: { s1: h.slot },
    bumpConversationsVersion: h.bump,
    // The harness's model badge reads the configured models (our side).
    settings: { availableModels: [] },
    updateSlot: h.updateSlot,
    agentConversationsAgentId: 'agent-7',
    insertConversationRow: h.insert,
    bumpProjectsVersion: h.bumpProjects,
  });
  const useChatStore = Object.assign((selector: (s: ReturnType<typeof state>) => unknown) => selector(state()), {
    getState: state,
  });
  return { useChatStore };
});

import { MessageActions } from '../message-actions';

const renderActions = (messageId?: string, isLastMessage = false) =>
  render(
    <Theme>
      <MessageActions content="Q3 sales were 4M." messageId={messageId} isLastMessage={isLastMessage} />
    </Theme>,
  );

afterEach(cleanup);

beforeEach(() => {
  vi.clearAllMocks();
  h.slot.convId = 'conv-1';
  h.slot.threadAgentId = undefined;
  h.slot.projectId = undefined;
  h.slot.isOwner = true;
  h.slot.forks = [];
  h.slot.isTemporaryChat = false;
});

describe('fork button on a message', () => {
  it('is not offered before the message has an id to fork at', () => {
    renderActions(undefined);
    expect(screen.queryByLabelText('chat.forkFromHere')).toBeNull();
  });

  it('is not offered on a chat that was shared with the user', () => {
    h.slot.isOwner = false;
    renderActions('msg-2');
    expect(screen.queryByLabelText('chat.forkFromHere')).toBeNull();
  });

  it('is not offered on a temporary chat', () => {
    h.slot.isTemporaryChat = true;
    renderActions('msg-2');
    expect(screen.queryByLabelText('chat.forkFromHere')).toBeNull();
  });

  it('still offers regenerate on a temporary chat, not fork', () => {
    h.slot.isTemporaryChat = true;
    renderActions('msg-2', true);
    expect(screen.queryByLabelText('chat.fork')).toBeNull();
    fireEvent.keyDown(screen.getByTestId('answer-more'), { key: 'Enter' });
    expect(screen.getByRole('menuitem', { name: 'chat.regenerate' })).toBeTruthy();
  });

  it('is still offered while ownership is not known yet', () => {
    h.slot.isOwner = null;
    renderActions('msg-2');
    expect(screen.getByLabelText('chat.forkFromHere')).toBeTruthy();
  });

  it('says "fork from here" on a message in the middle of the chat', () => {
    renderActions('msg-2', false);
    expect(screen.getByLabelText('chat.forkFromHere')).toBeTruthy();
    expect(screen.queryByLabelText('chat.fork')).toBeNull();
  });

  it('says "fork chat" on the last message', () => {
    renderActions('msg-9', true);
    expect(screen.getByLabelText('chat.fork')).toBeTruthy();
    expect(screen.queryByLabelText('chat.forkFromHere')).toBeNull();
  });

  it('forks an assistant chat at that message and opens the new chat', async () => {
    h.forkConversation.mockResolvedValue({ id: 'fork-9', title: 'Fork of A', projectId: undefined, forkedFrom: {}, messageCount: 2 });
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.push).toHaveBeenCalledWith('/chat/?conversationId=fork-9'));
    expect(h.forkConversation).toHaveBeenCalledWith('conv-1', 'msg-2');
    // The new chat is listed in Your chats at once, with no reload of the rail.
    expect(h.insert).toHaveBeenCalledWith(expect.objectContaining({ id: 'fork-9', title: 'Fork of A', isOwner: true }), 'conversations');
    expect(h.toastSuccess).toHaveBeenCalledWith('chat.toasts.forkSuccess');
  });

  it('adds the new fork to the original right away, so its "forked into" line needs no reload', async () => {
    h.forkConversation.mockResolvedValue({ id: 'fork-9', title: 'Fork of A', forkedFrom: {}, messageCount: 2 });
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.push).toHaveBeenCalled());
    expect(h.updateSlot).toHaveBeenCalledWith('s1', {
      forks: [{ conversationId: 'fork-9', title: 'Fork of A', fromMessageId: 'msg-2' }],
    });
  });

  it('keeps the forks the original already had', async () => {
    h.slot.forks = [{ conversationId: 'fork-1', title: 'Older', fromMessageId: 'msg-1' }];
    h.forkConversation.mockResolvedValue({ id: 'fork-9', title: 'Fork of A', forkedFrom: {}, messageCount: 2 });
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.push).toHaveBeenCalled());
    expect(h.updateSlot.mock.calls[0][1].forks.map((f: { conversationId: string }) => f.conversationId)).toEqual(['fork-1', 'fork-9']);
  });

  it('keeps a fork that a reload added while the request was in flight, and does not add it twice', async () => {
    h.forkConversation.mockImplementation(async () => {
      h.slot.forks = [{ conversationId: 'fork-9', title: 'Fork of A', fromMessageId: 'msg-2' }];
      return { id: 'fork-9', title: 'Fork of A', forkedFrom: {}, messageCount: 2 };
    });
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.push).toHaveBeenCalled());
    expect(h.updateSlot).not.toHaveBeenCalled();
  });

  it('does not touch the slot if it now holds a different chat', async () => {
    h.forkConversation.mockImplementation(async () => {
      h.slot.convId = 'conv-other';
      return { id: 'fork-9', title: 'Fork of A', forkedFrom: {}, messageCount: 2 };
    });
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.push).toHaveBeenCalled());
    expect(h.updateSlot).not.toHaveBeenCalled();
  });

  it('adds nothing when the fork fails', async () => {
    h.forkConversation.mockRejectedValue(new Error('boom'));
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.toastError).toHaveBeenCalled());
    expect(h.updateSlot).not.toHaveBeenCalled();
  });

  it("says why a fork was refused, in the server's words", async () => {
    h.forkConversation.mockRejectedValue(
      serverRefusal(409, nodeError('HTTP_CONFLICT', 'Wait for the answer to finish before forking', 'req-fk-1')),
    );
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() =>
      expect(h.toastError).toHaveBeenCalledWith('chat.toasts.forkError', {
        description: 'Wait for the answer to finish before forking. Reference: req-fk-1',
        showCloseButton: true,
      }),
    );
  });

  it('forks an agent chat through the agent route and stays on that agent', async () => {
    h.slot.threadAgentId = 'agent-7';
    h.forkAgentConversation.mockResolvedValue({ id: 'fork-3', title: 'Fork of A', forkedFrom: {}, messageCount: 4 });
    renderActions('msg-4');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.push).toHaveBeenCalledWith('/chat/?agentId=agent-7&conversationId=fork-3'));
    expect(h.forkAgentConversation).toHaveBeenCalledWith('agent-7', 'conv-1', 'msg-4');
    expect(h.forkConversation).not.toHaveBeenCalled();
    // Listed with that agent's chats, not in Your chats.
    expect(h.insert).toHaveBeenCalledWith(expect.objectContaining({ id: 'fork-3' }), 'agentConversations');
  });

  it('opens the fork inside the project the server kept it in', async () => {
    h.forkConversation.mockResolvedValue({ id: 'fork-5', title: 'Fork of A', projectId: 'proj-1', forkedFrom: {}, messageCount: 2 });
    h.slot.projectId = 'proj-old';
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.push).toHaveBeenCalledWith('/chat/?projectId=proj-1&conversationId=fork-5'));
    // Its project's own rail lists it.
    expect(h.bumpProjects).toHaveBeenCalled();
  });

  it('does not bring back a project the server dropped from the fork', async () => {
    h.forkConversation.mockResolvedValue({ id: 'fork-6', title: 'Fork of A', forkedFrom: {}, messageCount: 2 });
    h.slot.projectId = 'proj-lost';
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.push).toHaveBeenCalledWith('/chat/?conversationId=fork-6'));
  });

  it('tells the user and stays on the current chat when the fork fails', async () => {
    h.slot.projectId = 'proj-old';
    h.forkConversation.mockRejectedValue(new Error('nope'));
    renderActions('msg-2');

    fireEvent.click(screen.getByLabelText('chat.forkFromHere'));

    await waitFor(() => expect(h.toastError).toHaveBeenCalledWith('chat.toasts.forkError', expect.anything()));
    expect(h.push).not.toHaveBeenCalled();
    expect(h.insert).not.toHaveBeenCalled();
  });
});
