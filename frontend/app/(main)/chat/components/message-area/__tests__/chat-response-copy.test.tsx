/**
 * What a reply hands its copy / read-aloud actions: the reply's own answer,
 * or the question card's text while that card still waits for an answer.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { AskUserQuestionPayload, MessagePart } from '../../../types';
import type { CitedAnswer } from '../../../utils/cited-answer';
import { buildCitationMapsFromStreaming } from '../response-tabs/citations/utils';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: {} }));
vi.mock('../../../streaming', () => ({ streamMessageForSlot: vi.fn() }));
const actionsContent = vi.hoisted(() => ({ value: undefined as string | undefined, earlier: undefined as string[] | undefined }));
vi.mock('../message-actions', () => ({
  MessageActions: ({ content, earlierAnswers }: { content: string; earlierAnswers?: CitedAnswer[] }) => {
    actionsContent.value = content;
    actionsContent.earlier = earlierAnswers?.map((reply) => reply.text);
    return null;
  },
}));

import { ChatResponse } from '../chat-response';
import { useChatStore } from '../../../store';

const PAYLOAD: AskUserQuestionPayload = {
  name: 'ask_user_question',
  questions: [
    {
      uuid: 'q1',
      question: 'What should the essay be about?',
      multiSelect: false,
      options: [
        { id: 'edu', label: 'Education', isUserInput: false },
        { id: 'tech', label: 'Technology', isUserInput: false },
      ],
    },
  ],
};
const ESSAY = '# Technology\n\nTechnology has changed **how we work**.';

function setCard(status: 'pending' | 'submitted') {
  useChatStore.setState({
    activeSlotId: 'slot-1',
    slots: {
      'slot-1': {
        pendingAskUserQuestion: {
          assistantMessageId: 'reply-1',
          payload: PAYLOAD,
          answers: status === 'pending' ? {} : { q1: { questionUuid: 'q1', selectedOptionIds: ['tech'], userInputs: {} } },
          status,
        },
      } as never,
    },
  });
}

beforeEach(() => {
  installBrowserShims();
  actionsContent.value = undefined;
});

afterEach(() => {
  cleanup();
  useChatStore.setState({ activeSlotId: null, slots: {} });
});

describe('ChatResponse, content handed to the copy actions', () => {
  it('is the answer written after the question card was answered', () => {
    setCard('submitted');
    renderInTheme(<ChatResponse question="write an essay" answer={ESSAY} messageId="reply-1" isLastMessage />);

    expect(actionsContent.value).toBe(ESSAY);
  });

  it('Copy gets the earlier replies as the chat shows them, without the message added between; read aloud takes the last', () => {
    const maps = buildCitationMapsFromStreaming([
      { content: 'Once.', chunkIndex: 1, citationType: 'vectordb|document', metadata: { recordId: 'r1', recordName: 'Tales.pdf' } } as never,
    ]);
    const parts: MessagePart[] = [
      { type: 'text', content: 'Let me search.' },
      { type: 'tool_call', toolCallId: 't1', toolName: 'search', status: 'completed' },
      { type: 'text', content: 'The story [1](/record/r1/preview#blockIndex=2).' },
      { type: 'user_input', content: 'Now say quince', messageSeq: 1 },
      { type: 'text', content: 'quince', isFinal: true },
    ];
    renderInTheme(<ChatResponse question="a story" answer="quince" messageId="reply-1" isLastMessage persistedParts={parts} citationMaps={maps} />);

    expect(actionsContent.earlier).toEqual(['The story [1].']);
    expect(actionsContent.value).toBe('quince');
  });

  it('is the question card while it still waits for an answer', () => {
    setCard('pending');
    renderInTheme(<ChatResponse question="write an essay" answer="" messageId="reply-1" isLastMessage />);

    expect(actionsContent.value).toContain('What should the essay be about?');
    expect(actionsContent.value).toContain('Technology');
  });

  it('Copy keeps the earlier replies the row shows while the question card waits', () => {
    setCard('pending');
    const parts: MessagePart[] = [
      { type: 'text', content: 'The story.' },
      { type: 'user_input', content: 'Now an essay', messageSeq: 1 },
    ];
    renderInTheme(<ChatResponse question="a story" answer="" messageId="reply-1" isLastMessage persistedParts={parts} />);

    expect(actionsContent.earlier).toEqual(['The story.']);
    expect(actionsContent.value).toContain('What should the essay be about?');
  });
});
