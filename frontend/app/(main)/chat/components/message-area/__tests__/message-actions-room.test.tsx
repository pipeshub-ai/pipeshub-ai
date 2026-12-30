/**
 * Every answer's row (the design's AnswerToolbar): Sources, Copy, a group chat's Reply, Fork, a group chat's Share, then
 * ⋯ with Read aloud, Regenerate, Like and Dislike. A like or dislike you set stays on the row.
 */
import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';

const h = vi.hoisted(() => ({
  submitFeedback: vi.fn(),
  submitAgentFeedback: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  slot: { convId: 'conv-1', threadAgentId: undefined as string | undefined, isOwner: true },
  speaking: false,
}));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en-US' } }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-chat-speech-synthesis', () => ({
  useChatSpeechSynthesis: () => ({ isSupported: true, isSpeaking: h.speaking, speak: vi.fn(), stop: vi.fn() }),
}));
vi.mock('@/lib/store/command-store', () => ({
  useCommandStore: { getState: () => ({ dispatch: vi.fn(), register: vi.fn(), unregister: vi.fn() }) },
}));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: h.toastSuccess, error: h.toastError } }));
vi.mock('@/app/(main)/agents/api', () => ({ AgentsApi: {} }));
vi.mock('../../../api', () => ({
  ChatApi: { submitFeedback: h.submitFeedback, submitAgentFeedback: h.submitAgentFeedback },
}));
vi.mock('../../../store', () => {
  // The model label reads the configured models.
  const state = () => ({ activeSlotId: 's1', slots: { s1: h.slot }, settings: { availableModels: [] } });
  const useChatStore = Object.assign((selector: (s: ReturnType<typeof state>) => unknown) => selector(state()), {
    getState: state,
  });
  return { useChatStore };
});

import { MessageActions } from '../message-actions';

// The chips sit in a Radix popover, which measures its anchor.
globalThis.ResizeObserver ??= class {
  observe() {}
  unobserve() {}
  disconnect() {}
} as unknown as typeof ResizeObserver;

type Props = React.ComponentProps<typeof MessageActions>;
const show = (props: Partial<Props> = {}) =>
  render(
    <Theme>
      <MessageActions
        content="Q3 sales were 4M."
        messageId="msg-1"
        isLastMessage
        allowFeedback
        allowFork
        allowRegenerate
        room={{ sources: <button type="button">Sources</button>, onReply: vi.fn(), share: <button type="button">Share</button> }}
        {...props}
      />
    </Theme>,
  );
const row = () =>
  Array.from(screen.getByTestId('message-actions').querySelectorAll('button')).map((b) => b.getAttribute('aria-label') ?? b.textContent);
const menu = () => {
  fireEvent.keyDown(screen.getByTestId('answer-more'), { key: 'Enter' });
  return screen.getAllByRole('menuitem').map((m) => m.textContent);
};

afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
  h.speaking = false;
});

describe("a group chat's answer row", () => {
  it('runs Sources, Copy, Reply, Fork, Share, then ⋯ with Read aloud, Regenerate, Like and Dislike', () => {
    show();
    expect(row()).toEqual(['Sources', 'chat.copy', 'chat.selectionActions.reply', 'chat.fork', 'Share', 'common.moreOptions']);
    expect(menu()).toEqual(['chat.readAloud', 'chat.regenerate', 'chat.like', 'chat.dislike']);
    expect(screen.getByRole('menu').querySelector('[role="separator"]')).not.toBeNull();
  });

  it("Reply's tooltip is the room's hint when it gives one, and Reply's name stays Reply", async () => {
    show({ room: { onReply: vi.fn(), replyHint: 'Reply to continue from this answer' } });
    const reply = screen.getByLabelText('chat.selectionActions.reply');
    reply.focus();
    expect((await screen.findByRole('tooltip')).textContent).toBe('Reply to continue from this answer');
  });

  it('keeps Regenerate off an older answer, and Reply, Fork and Sources off where the room gives none', () => {
    show({ isLastMessage: false, allowFork: false, room: {} });
    expect(row()).toEqual(['chat.copy', 'common.moreOptions']);
    expect(menu()).toEqual(['chat.readAloud', 'chat.like', 'chat.dislike']);
  });

  it('keeps a like you set on the row, filled and pressed, and offers the other rating in ⋯', () => {
    show({ feedbackInfo: { value: 'like' } });
    expect(row()).toEqual(['Sources', 'chat.copy', 'chat.selectionActions.reply', 'chat.fork', 'Share', 'chat.like', 'common.moreOptions']);
    expect(screen.getByLabelText('chat.like').getAttribute('aria-pressed')).toBe('true');
    expect(menu()).toEqual(['chat.readAloud', 'chat.regenerate', 'chat.dislike']);
  });

  it('sits close under the answer, its first glyph on the text\'s left edge, with no air of its own under it', () => {
    const bar = () => screen.getByTestId('message-actions');
    const lead = () => bar().firstElementChild as HTMLElement;
    show({ room: { onReply: vi.fn() } });
    expect(bar().style.marginTop).toBe('var(--space-2)');
    expect(bar().style.paddingBottom).toBe('0px');
    // Copy's 32 px box pads its 16 px glyph by 8: the row starts 8 to the left.
    expect(lead().style.marginInlineStart).toBe('calc(var(--space-2) * -1)');
    cleanup();
    // Sources first: its own 6 px inline padding.
    show();
    expect(lead().style.marginInlineStart).toBe('calc(var(--space-1) * -1.5)');
    cleanup();
    // A 1:1 chat keeps its gaps and edge.
    show({ room: undefined });
    expect(bar().style.marginTop).toBe('var(--space-5)');
    expect(bar().style.paddingBottom).toBe('var(--space-4)');
    expect(lead().style.marginInlineStart).toBe('');
  });

  it('puts Stop speaking on the row while it reads aloud', () => {
    h.speaking = true;
    show();
    expect(row()).toContain('chat.stopReading');
    expect(menu()).not.toContain('chat.readAloud');
  });

  it('opens the Like form from ⋯, then hands the focus back to ⋯ when it closes', async () => {
    show();
    fireEvent.keyDown(screen.getByTestId('answer-more'), { key: 'Enter' });
    fireEvent.click(screen.getByRole('menuitem', { name: 'chat.like' }));
    expect(await screen.findByText('chat.feedbackCategoryExcellentAnswer')).toBeTruthy();
    fireEvent.keyDown(document.activeElement ?? document.body, { key: 'Escape' });
    await waitFor(() => expect(screen.queryByText('chat.feedbackCategoryExcellentAnswer')).toBeNull());
    expect(document.activeElement).toBe(screen.getByTestId('answer-more'));
  });

  it('a 1:1 chat has the same row less Reply and Share: Sources, Copy, Fork, then ⋯ with the rest', () => {
    show({ room: undefined, leadingActions: <button type="button">Sources</button> });
    expect(row()).toEqual(['Sources', 'chat.copy', 'chat.fork', 'common.moreOptions']);
    expect(menu()).toEqual(['chat.readAloud', 'chat.regenerate', 'chat.like', 'chat.dislike']);
  });

  it('a 1:1 chat keeps a rating you set on the row too, and offers the other one in ⋯', () => {
    show({ room: undefined, feedbackInfo: { value: 'dislike' } });
    expect(row()).toEqual(['chat.copy', 'chat.fork', 'chat.dislike', 'common.moreOptions']);
    expect(screen.getByLabelText('chat.dislike').getAttribute('aria-pressed')).toBe('true');
    expect(menu()).toEqual(['chat.readAloud', 'chat.regenerate', 'chat.like']);
  });
});
