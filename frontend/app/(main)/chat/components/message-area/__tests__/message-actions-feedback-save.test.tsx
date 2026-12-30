/** Like and Dislike show as set only once the rating is saved: a failed save leaves the rating as it was. */
import React from 'react';
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';
import { render, screen, fireEvent, waitFor, cleanup } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { nodeError, serverRefusal } from '@/lib/api/__tests__/server-refusal';

const h = vi.hoisted(() => ({
  submitFeedback: vi.fn(),
  submitAgentFeedback: vi.fn(),
  toastSuccess: vi.fn(),
  toastError: vi.fn(),
  slot: { convId: 'conv-1', threadAgentId: undefined as string | undefined, isOwner: true },
}));

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('react-i18next', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-i18next')>()),
  useTranslation: () => ({ t: (key: string) => key, i18n: { language: 'en-US' } }),
}));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-chat-speech-synthesis', () => ({
  useChatSpeechSynthesis: () => ({ isSupported: false, isSpeaking: false, speak: vi.fn(), stop: vi.fn() }),
}));
vi.mock('@/lib/store/command-store', () => ({ useCommandStore: { getState: () => ({ dispatch: vi.fn() }) } }));
vi.mock('@/lib/store/toast-store', () => ({ toast: { success: h.toastSuccess, error: h.toastError } }));
vi.mock('@/app/(main)/agents/api', () => ({ AgentsApi: {} }));
vi.mock('../../../api', () => ({
  ChatApi: { submitFeedback: h.submitFeedback, submitAgentFeedback: h.submitAgentFeedback },
}));
vi.mock('../../../store', () => {
  // The store always holds its settings; the answer's actions read the models the app knows.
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

const renderActions = (saved?: 'like' | 'dislike') =>
  render(
    <Theme>
      <MessageActions content="Q3 sales were 4M." messageId="msg-1" allowFeedback feedbackInfo={{ value: saved }} />
    </Theme>,
  );

/** Rates from ⋯, where an unset rating waits; a set one is on the row. */
const openForm = (button: 'chat.like' | 'chat.dislike') => {
  fireEvent.keyDown(screen.getByTestId('answer-more'), { key: 'Enter' });
  fireEvent.click(screen.getByRole('menuitem', { name: button }));
};
const rate = async (button: 'chat.like' | 'chat.dislike', chip: string) => {
  openForm(button);
  fireEvent.click(await screen.findByText(chip));
};
/** Whether the rating shows as set: its button is on the row and pressed. */
const pressed = (button: 'chat.like' | 'chat.dislike') =>
  screen.queryByLabelText(button)?.getAttribute('aria-pressed') === 'true';

afterEach(cleanup);
beforeEach(() => {
  vi.clearAllMocks();
  h.slot.threadAgentId = undefined;
});

describe('a rating that could not be saved', () => {
  it('leaves Like un-pressed and says so', async () => {
    h.submitFeedback.mockRejectedValue(Object.assign(new Error('Conversation not found'), { statusCode: 404 }));
    renderActions();
    await rate('chat.like', 'chat.feedbackCategoryExcellentAnswer');
    await waitFor(() => expect(h.toastError).toHaveBeenCalledWith('chat.feedbackError', expect.anything()));
    expect(pressed('chat.like')).toBe(false);
    expect(h.toastSuccess).not.toHaveBeenCalled();
  });

  it('leaves Dislike un-pressed, and an earlier Like still pressed', async () => {
    h.submitFeedback.mockResolvedValueOnce(undefined).mockRejectedValueOnce(new Error('down'));
    renderActions();
    await rate('chat.like', 'chat.feedbackCategoryExcellentAnswer');
    await waitFor(() => expect(pressed('chat.like')).toBe(true));
    await rate('chat.dislike', 'chat.feedbackCategoryIncorrectInfo');
    await waitFor(() => expect(h.toastError).toHaveBeenCalledWith('chat.feedbackError', expect.anything()));
    expect(pressed('chat.dislike')).toBe(false);
    expect(pressed('chat.like')).toBe(true);
  });
});

describe("a rating the server refused says why (E10a)", () => {
  it("puts the server's reason and reference under the title", async () => {
    h.submitFeedback.mockRejectedValue(
      serverRefusal(403, nodeError('HTTP_FORBIDDEN', 'Only participants of this chat can rate its answers', 'req-fb-1')),
    );
    renderActions();
    await rate('chat.like', 'chat.feedbackCategoryExcellentAnswer');
    await waitFor(() =>
      expect(h.toastError).toHaveBeenCalledWith('chat.feedbackError', {
        description: 'Only participants of this chat can rate its answers. Reference: req-fb-1',
        showCloseButton: true,
      }),
    );
  });
});

describe('a rating that was saved', () => {
  it('presses the button, in an agent thread too, through the agent feedback call', async () => {
    h.slot.threadAgentId = 'ops-quokka';
    h.submitAgentFeedback.mockResolvedValue(undefined);
    renderActions();
    await rate('chat.like', 'chat.feedbackCategoryExcellentAnswer');
    await waitFor(() => expect(pressed('chat.like')).toBe(true));
    expect(h.submitAgentFeedback).toHaveBeenCalledWith('ops-quokka', 'conv-1', 'msg-1', { isHelpful: true, categories: ['excellent_answer'] });
    expect(h.submitFeedback).not.toHaveBeenCalled();
  });
});

describe('a Like form closed without a reason', () => {
  const openLike = async (saved?: 'dislike') => {
    renderActions(saved);
    openForm('chat.like');
    await screen.findByText('chat.feedbackCategoryExcellentAnswer');
  };

  it('saves the Like once', async () => {
    h.submitFeedback.mockResolvedValue(undefined);
    await openLike();
    fireEvent.click(screen.getByLabelText('common.close'));
    await waitFor(() => expect(pressed('chat.like')).toBe(true));
    fireEvent.click(screen.getByLabelText('chat.like'));
    fireEvent.click(await screen.findByLabelText('common.close'));
    expect(h.submitFeedback.mock.calls).toEqual([['conv-1', 'msg-1', { isHelpful: true }]]);
  });

  it('saves nothing when the press that closed it was on Dislike', async () => {
    await openLike('dislike');
    // Radix listens for a press outside only from the next tick on.
    await new Promise((resolve) => setTimeout(resolve, 0));
    fireEvent.pointerDown(screen.getByLabelText('chat.dislike'));
    await waitFor(() => expect(screen.queryByText('chat.feedbackCategoryExcellentAnswer')).toBeNull());
    expect(h.submitFeedback).not.toHaveBeenCalled();
  });

  describe('by opening ⋯, where a Dislike not set yet is', () => {
    const openMore = async () => {
      await openLike();
      fireEvent.keyDown(screen.getByTestId('answer-more'), { key: 'Enter' });
      await waitFor(() => expect(screen.queryByText('chat.feedbackCategoryExcellentAnswer')).toBeNull());
      expect(h.submitFeedback).not.toHaveBeenCalled();
    };

    it('saves nothing when Dislike is picked there', async () => {
      await openMore();
      fireEvent.click(screen.getByRole('menuitem', { name: /chat\.dislike/ }));
      await screen.findByText('chat.feedbackCategoryIncorrectInfo');
      expect(h.submitFeedback).not.toHaveBeenCalled();
    });

    it('saves the Like when the menu closes with no pick', async () => {
      h.submitFeedback.mockResolvedValue(undefined);
      await openMore();
      fireEvent.keyDown(screen.getByRole('menu'), { key: 'Escape' });
      await waitFor(() => expect(pressed('chat.like')).toBe(true));
      expect(h.submitFeedback.mock.calls).toEqual([['conv-1', 'msg-1', { isHelpful: true }]]);
    });
  });
});
