/** An answer that shows nothing new for a while says so under "Thinking…", and stops saying it as soon as it moves or ends. */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { MessagePart } from '../../../types';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('../../../streaming', () => ({ streamMessageForSlot: vi.fn() }));
vi.mock('../../../runtime', () => ({ buildStreamChatRequestForSlot: () => ({ query: 'q' }) }));
vi.mock('@/lib/hooks/use-chat-speech-config', () => ({ useChatSpeechConfig: () => ({ hasTts: false, isLoading: false }) }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/knowledge-base/api', () => ({ KnowledgeBaseApi: {} }));

import { ChatResponse } from '../chat-response';
import { SLOW_ANSWER_MS } from '../slow-answer-note';
import { useChatStore } from '../../../store';

const SLOW = 'This is taking longer than usual. You can keep waiting or stop.';
const tool = (id: string): MessagePart => ({ type: 'tool_call', toolCallId: id, toolName: 'search', status: 'running' }) as MessagePart;

function row({ streaming = true, content = '', parts }: { streaming?: boolean; content?: string; parts?: MessagePart[] } = {}) {
  return (
    <Theme>
      <ChatResponse question="Why?" answer={streaming ? '' : 'Because.'} isStreaming={streaming} streamingContent={content} streamingParts={parts} messageId="row-1" isLastMessage />
    </Theme>
  );
}
const wait = (ms: number) => act(() => { vi.advanceTimersByTime(ms); });
const slow = () => screen.queryByText(SLOW);

let slotId = '';
beforeEach(() => {
  vi.useFakeTimers();
  slotId = useChatStore.getState().createSlot('conv-1');
  useChatStore.setState({ activeSlotId: slotId });
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe('an answer with nothing new to show', () => {
  it('says it is slow after the wait, not before, in a polite live region', () => {
    render(row());
    wait(SLOW_ANSWER_MS - 1);
    expect(slow()).toBeNull();
    wait(1);
    expect(slow()?.closest('[role="status"]')).toBeTruthy();
  });

  it('waits again from each step', () => {
    const { rerender } = render(row());
    wait(SLOW_ANSWER_MS - 1);
    rerender(row({ parts: [tool('t1')] }));
    wait(SLOW_ANSWER_MS - 1);
    expect(slow()).toBeNull();
    wait(1);
    expect(slow()).toBeTruthy();
    rerender(row({ parts: [tool('t1'), tool('t2')] }));
    expect(slow()).toBeNull();
  });

  it('stops saying it once the answer ends, or Stop is pressed', () => {
    const { rerender } = render(row());
    wait(SLOW_ANSWER_MS);
    expect(slow()).toBeTruthy();
    act(() => useChatStore.getState().updateSlot(slotId, { stopping: true }));
    expect(slow()).toBeNull();
    act(() => useChatStore.getState().updateSlot(slotId, { stopping: false }));
    wait(SLOW_ANSWER_MS);
    expect(slow()).toBeTruthy();
    rerender(row({ streaming: false }));
    expect(slow()).toBeNull();
    wait(SLOW_ANSWER_MS);
    expect(slow()).toBeNull();
  });
});
