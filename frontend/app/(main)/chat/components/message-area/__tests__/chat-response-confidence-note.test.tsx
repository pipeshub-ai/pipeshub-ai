/**
 * An extension's note beside the answer's confidence level (`confidenceNote`): after a dot beside a real level, alone
 * in its place when the answer ended with none. While the answer streams, the level's place is kept, unseen.
 */
import React from 'react';
import { describe, it, expect, vi, afterEach } from 'vitest';
import { render, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';

vi.mock('@/config', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/config')>();
  return {
    ...real,
    chatSlots: {
      ...real.chatSlots,
      useResponseExtension: () => ({
        hideTabs: false,
        hideConfidence: false,
        allowRegenerate: true,
        confidenceNote: <span data-testid="note">Shared with you</span>,
      }),
    },
  };
});
vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('../../../streaming', () => ({ streamMessageForSlot: vi.fn() }));
vi.mock('../../../runtime', () => ({ buildStreamChatRequestForSlot: () => ({ query: 'q' }) }));
vi.mock('@/lib/hooks/use-chat-speech-config', () => ({
  useChatSpeechConfig: () => ({ hasTts: false, isLoading: false }),
}));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('../answer-content', () => ({
  AnswerContent: ({ content }: { content: string }) => <div data-testid="answer">{content}</div>,
}));
vi.mock('@/knowledge-base/api', () => ({ KnowledgeBaseApi: {} }));

import { ChatResponse } from '../chat-response';

afterEach(cleanup);

const ANSWER = 'Code freeze starts ten days before each release. The release captain cuts the branch.';

const draw = (streaming: boolean, confidence?: string) => (
  <Theme>
    <ChatResponse
      question="When is the freeze?"
      answer={streaming ? '' : ANSWER}
      isStreaming={streaming}
      streamingContent={streaming ? ANSWER : ''}
      {...(confidence ? { confidence: confidence as never } : {})}
      messageId="row-1"
      isLastMessage
    />
  </Theme>
);

/** The note's line: what is drawn beside the note, as the reader sees it. */
function line(view: HTMLElement) {
  const note = view.querySelector('[data-testid="note"]') as HTMLElement;
  const row = note.parentElement as HTMLElement;
  const shown = [...row.children].filter((el) => el !== note && (el as HTMLElement).style.visibility !== 'hidden');
  return {
    dots: shown.filter((el) => el.textContent === '·').length,
    placeholders: row.querySelectorAll('[aria-hidden="true"][tabindex="-1"]').length,
  };
}

describe("an extension's note beside the confidence level", () => {
  it('an answer that streamed and ended with no level: the note alone, with no kept place or dot before it', () => {
    const { container, rerender } = render(draw(true));
    rerender(draw(false));
    expect(line(container)).toEqual({ dots: 0, placeholders: 0 });
  });

  it('an answer that ended with a level: the level, a dot, then the note', () => {
    const { container, rerender } = render(draw(true));
    rerender(draw(false, 'High'));
    expect(line(container)).toEqual({ dots: 1, placeholders: 0 });
  });

  it('while it streams: the level\'s place is kept, unseen, and no dot shows', () => {
    const { container } = render(draw(true));
    expect(line(container)).toEqual({ dots: 0, placeholders: 1 });
  });
});
