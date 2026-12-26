/**
 * "View activity" is its asker's alone, whoever owns the chat: a run's activity can name records nobody else may open.
 * The owner of a chat on the harness, reading an answer someone the chat is shared with asked, is offered none of it:
 * not on the answer's own run, nor, on the latest answer, on the run the owner's tab followed (its own last run, which
 * an answer with no run id fell back to). The asker keeps it.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { ConversationMessage, MessagePart } from '@/chat/types';

// The default build's answer rules, whichever build runs: set once the chat modules are loaded.
const slots = vi.hoisted(() => ({ chatExtension: null as unknown, chatSlots: null as unknown }));
vi.mock('@/config', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    get chatExtension() {
      return slots.chatExtension ?? actual.chatExtension;
    },
    get chatSlots() {
      return slots.chatSlots ?? actual.chatSlots;
    },
  };
});
vi.mock('next/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('next/navigation')>()),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn(), forward: vi.fn(), refresh: vi.fn() }),
}));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div role="status">Loading</div> }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/lib/api', async () => ({
  ...(await vi.importActual<object>('@/lib/api')),
  apiClient: { get: vi.fn(() => new Promise(() => {})), post: vi.fn(() => new Promise(() => {})) },
}));

const { defaultChatExtension, defaultChatSlots } = await import('../../../chat-extension');
slots.chatExtension = defaultChatExtension;
slots.chatSlots = defaultChatSlots;
const { useAuthStore } = await import('@/config');
const { ChatResponse } = await import('../chat-response');
const { useChatStore } = await import('@/chat/store');
const { useFeatureFlagsStore } = await import('@/lib/store/feature-flags-store');

const initialChat = useChatStore.getState();
const ANSWER = 'Routes /v1/legacy and /v1/old were removed.';
const PARTS: MessagePart[] = [{ type: 'text', content: ANSWER, isFinal: true }];
// The run the owner's tab followed last: their own earlier run.
const FOLLOWED = { sessionId: 'conv-1', runId: 'run-owner-earlier' };

/** The owner's tab of a chat on the harness, with one turn: `sender` asked it (`undefined`: the owner). */
function openAsOwner(sender: string | undefined) {
  const rows = [
    { _id: 'q1', messageType: 'user_query', content: 'Which routes are removed?', ...(sender ? { senderId: sender } : {}) },
    { _id: 'a1', messageType: 'bot_response', content: ANSWER },
  ] as unknown as ConversationMessage[];
  const store = useChatStore.getState();
  const slotId = store.createSlot('conv-1');
  store.updateSlot(slotId, {
    isInitialized: true,
    isOwner: true,
    durable: true,
    rawMessages: rows,
    lastDurableRun: FOLLOWED,
    sentRunId: FOLLOWED.runId,
  } as never);
  store.setActiveSlot(slotId);
}

function renderLatest(runId: string | undefined) {
  return render(
    <Theme>
      <ChatResponse
        question="Which routes are removed?"
        answer={ANSWER}
        messageId="a1"
        rowId="a1"
        persistedParts={PARTS}
        runId={runId}
        isLastMessage
        pair={{ key: 'a1', messageId: 'a1', question: 'Which routes are removed?', answer: ANSWER, isStreaming: false } as never}
      />
    </Theme>,
  );
}

const viewActivity = () => screen.queryByRole('button', { name: /View activity/ });

beforeEach(() => {
  useChatStore.setState(initialChat, true);
  useFeatureFlagsStore.setState({ flags: {} });
  useAuthStore.setState({ user: { id: 'owner' } } as never);
});
afterEach(cleanup);

describe("the owner reads an answer someone the chat is shared with asked", () => {
  it('OA-1: the latest one, with no run id: no View activity (it took the run the owner\'s tab followed)', () => {
    openAsOwner('editor');
    renderLatest(undefined);
    expect(screen.getByText(ANSWER)).toBeTruthy();
    expect(viewActivity()).toBeNull();
  });

  it('OA-2: one that names its run: no View activity', () => {
    openAsOwner('editor');
    renderLatest('run-editor');
    expect(viewActivity()).toBeNull();
  });
});

describe('the owner reads their own answer', () => {
  it('OA-3: keeps View activity, on its own run and, the latest, on the run the tab followed', () => {
    openAsOwner(undefined);
    const { unmount } = renderLatest('run-owner');
    expect(viewActivity()).not.toBeNull();
    unmount();
    useChatStore.setState(initialChat, true);
    openAsOwner('owner');
    renderLatest(undefined);
    expect(viewActivity()).not.toBeNull();
  });
});
