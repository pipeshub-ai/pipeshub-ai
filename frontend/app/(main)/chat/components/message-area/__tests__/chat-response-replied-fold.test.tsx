/** A question card typed past in the chat: its open steps fold when the reply's run ends, as a reload shows them. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { AskUserQuestionPayload, MessagePart } from '../../../types';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: {} }));
vi.mock('../../../streaming', () => ({ streamMessageForSlot: vi.fn() }));

import { ChatResponse } from '../chat-response';
import { useChatStore } from '../../../store';

const PAYLOAD: AskUserQuestionPayload = {
  name: 'ask_user_question',
  questions: [
    {
      uuid: 'q1',
      question: 'Which region?',
      multiSelect: false,
      options: [
        { id: 'eu', label: 'EU', isUserInput: false },
        { id: 'us', label: 'US', isUserInput: false },
      ],
    },
  ],
};
const PARTS: MessagePart[] = [{ type: 'tool_call', toolCallId: 'c1', toolName: 'web_search', status: 'completed' }];

const row = (props: Partial<React.ComponentProps<typeof ChatResponse>>) => (
  <Theme>
    <ChatResponse question="Plan it" answer="" messageId="reply-1" citationMessageRowKey="reply-1" persistedParts={PARTS} {...props} />
  </Theme>
);
const steps = () => screen.getByTestId('chat-activity-card').querySelector('[role="button"][aria-expanded]')!;
let slotId = '';
const slot = (patch: Record<string, unknown>) => act(() => useChatStore.getState().updateSlot(slotId, patch as never));

beforeEach(() => {
  installBrowserShims();
  slotId = useChatStore.getState().createSlot('conv-1');
  useChatStore.setState({ activeSlotId: slotId });
});

afterEach(() => {
  cleanup();
  useChatStore.setState({ activeSlotId: null, slots: {} });
});

describe('ChatResponse: a question card typed past in the chat', () => {
  it('folds its open steps once the reply\'s run ends, not before', () => {
    slot({ pendingAskUserQuestion: { assistantMessageId: 'reply-1', payload: PAYLOAD, answers: {}, status: 'pending' } });
    const { rerender } = render(row({ isLastMessage: true }));
    expect(steps().getAttribute('aria-expanded')).toBe('true');

    // A reply typed in the chat: the card is saved as replied, and the reply's run streams.
    slot({ pendingAskUserQuestion: null, isStreaming: true });
    rerender(row({ isLastMessage: false, persistedAskUserQuestion: { ...PAYLOAD, repliedInChat: true } }));
    expect(steps().getAttribute('aria-expanded')).toBe('true');

    slot({ isStreaming: false });
    expect(steps().getAttribute('aria-expanded')).toBe('false');
  });

  it('folds at once when the reply comes in after its run ended, as from another tab', () => {
    slot({ pendingAskUserQuestion: { assistantMessageId: 'reply-1', payload: PAYLOAD, answers: {}, status: 'pending' } });
    const { rerender } = render(row({ isLastMessage: true }));
    expect(steps().getAttribute('aria-expanded')).toBe('true');

    // A history refresh with no run in this chat: the card arrives already replied.
    slot({ pendingAskUserQuestion: null });
    rerender(row({ isLastMessage: false, persistedAskUserQuestion: { ...PAYLOAD, repliedInChat: true } }));
    expect(steps().getAttribute('aria-expanded')).toBe('false');
  });

  it('stays open while the reply\'s run goes on where this page does not stream it, and folds when it ends', () => {
    slot({ pendingAskUserQuestion: { assistantMessageId: 'reply-1', payload: PAYLOAD, answers: {}, status: 'pending' } });
    const { rerender } = render(row({ isLastMessage: true }));

    // The card comes in replied while the server still runs the reply, which this page does not stream.
    slot({ pendingAskUserQuestion: null, remoteRunInProgress: true });
    rerender(row({ isLastMessage: false, persistedAskUserQuestion: { ...PAYLOAD, repliedInChat: true } }));
    expect(steps().getAttribute('aria-expanded')).toBe('true');

    slot({ remoteRunInProgress: false });
    expect(steps().getAttribute('aria-expanded')).toBe('false');
  });
});
