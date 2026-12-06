import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import type { CitationMaps } from '../response-tabs/citations/types';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string, vars?: Record<string, unknown>) => (key === 'answerChoices.option' ? `Option ${String(vars?.number)}` : key) }),
}));
vi.mock('../../../store', () => ({
  useChatStore: (select: (state: unknown) => unknown) =>
    select({ activeSlotId: 's1', slots: { s1: { isStreaming: false }, s2: { isStreaming: false } } }),
}));
const chooseAnswerChoice = vi.fn(async () => true);
vi.mock('../../../answer-choice-send', () => ({ chooseAnswerChoice: (...args: unknown[]) => chooseAnswerChoice(...(args as [])) }));

const { AnswerChoicesSlot } = await import('../answer-choices-slot');
const { AnswerSlotContext } = await import('../answer-slot-scope');

const BLOCK = { id: 'blk-1', label: 'Pick another', options: [{ id: 'o1', recordId: 'rec-a' }, { id: 'o2' }] };
const TITLE = 'Confidential merger memo';
const MAPS = {
  citations: { c1: { recordId: 'rec-a', recordName: TITLE } },
  sources: { 'rec-a': 'c1' },
  sourcesOrder: ['rec-a'],
  citationsOrder: {},
} as unknown as CitationMaps;

describe('a pick from the choices under an answer', () => {
  afterEach(cleanup);

  it('sends the block label and the option number as the text, never the record name the option shows', () => {
    render(
      <Theme>
        <AnswerChoicesSlot block={BLOCK} citationMaps={MAPS} />
      </Theme>,
    );
    const buttons = screen.getAllByTestId('answer-choice');
    expect(buttons[0]!.textContent).toBe(TITLE);
    fireEvent.click(buttons[0]!);
    expect(chooseAnswerChoice).toHaveBeenCalledWith('s1', BLOCK, 'o1', 'Pick another: Option 1');
    expect(JSON.stringify(chooseAnswerChoice.mock.calls)).not.toContain(TITLE);
  });

  it('sends into the chat the answer is drawn in, not the active one', () => {
    chooseAnswerChoice.mockClear();
    render(
      <Theme>
        <AnswerSlotContext.Provider value="s2">
          <AnswerChoicesSlot block={BLOCK} />
        </AnswerSlotContext.Provider>
      </Theme>,
    );
    fireEvent.click(screen.getAllByTestId('answer-choice')[1]!);
    expect(chooseAnswerChoice).toHaveBeenCalledWith('s2', BLOCK, 'o2', 'Pick another: Option 2');
  });
});
