import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import { AnswerChoices } from '../answer-choices';
import { answerChoiceMessage, answerChoiceName, answerChoicesOf } from '../../../answer-choices';
import type { CitationMaps } from '../response-tabs/citations/types';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string, vars?: Record<string, unknown>) => (key === 'answerChoices.option' ? `Option ${String(vars?.number)}` : key) }),
}));

const BLOCK = { id: 'blk-1', label: 'Pick another', options: [{ id: 'o1', recordId: 'rec-a' }, { id: 'o2', recordId: 'rec-b' }, { id: 'o3' }] };
const MAPS = {
  citations: { c1: { recordId: 'rec-a', recordName: 'Leave policy 2024' } },
  sources: { 'rec-a': 'c1' },
  sourcesOrder: ['rec-a'],
  citationsOrder: {},
} as unknown as CitationMaps;

const view = (props: Partial<React.ComponentProps<typeof AnswerChoices>> = {}) =>
  render(
    <Theme>
      <AnswerChoices block={BLOCK} citationMaps={MAPS} onChoose={() => undefined} {...props} />
    </Theme>,
  );

describe('answer choices', () => {
  afterEach(cleanup);

  it('shows the server label, names an option from the message own citations and numbers the rest', () => {
    view();
    expect(screen.getAllByText('Pick another').length).toBeGreaterThan(0);
    const labels = screen.getAllByTestId('answer-choice').map((b) => b.textContent);
    expect(labels).toEqual(['Leave policy 2024', 'Option 2', 'Option 3']);
  });

  it('shows no name for an option whose record is not among the readable citations', () => {
    view({ citationMaps: undefined });
    expect(screen.getAllByTestId('answer-choice').map((b) => b.textContent)).toEqual(['Option 1', 'Option 2', 'Option 3']);
  });

  it('sends the pick by option id and place, never the name shown for it', () => {
    const onChoose = vi.fn();
    view({ onChoose });
    fireEvent.click(screen.getAllByTestId('answer-choice')[1]!);
    expect(onChoose).toHaveBeenCalledWith('o2', 2);
    fireEvent.click(screen.getAllByTestId('answer-choice')[0]!);
    expect(onChoose).toHaveBeenLastCalledWith('o1', 1);
    expect(JSON.stringify(onChoose.mock.calls)).not.toContain('Leave policy 2024');
  });

  it('cannot be picked while a run is going', () => {
    const onChoose = vi.fn();
    view({ onChoose, disabled: true });
    fireEvent.click(screen.getAllByTestId('answer-choice')[0]!);
    expect(onChoose).not.toHaveBeenCalled();
  });

  it('keeps every option at least 44px tall to tap, and lets a long name wrap', () => {
    view();
    for (const button of screen.getAllByTestId('answer-choice')) {
      expect(parseFloat(button.style.minHeight)).toBeGreaterThanOrEqual(44);
      expect(button.style.height).toBe('auto');
    }
  });
});

describe('the block from a saved message', () => {
  it('is read as ids and the label, and nothing that is not a block', () => {
    expect(answerChoicesOf(BLOCK)).toEqual(BLOCK);
    expect(answerChoicesOf({ ...BLOCK, options: [{ id: 'o1', title: 'x' }] })).toEqual({ ...BLOCK, options: [{ id: 'o1' }] });
    for (const bad of [null, 'x', {}, { id: 'b', label: 'L', options: [] }, { id: 'b', label: '', options: [{ id: 'o' }] }, { id: 'b', label: 'L', options: [{ id: 1 }] }]) {
      expect(answerChoicesOf(bad)).toBeNull();
    }
  });

  it('resolves a name only from the citations', () => {
    expect(answerChoiceName({ id: 'o1', recordId: 'rec-a' }, MAPS)).toBe('Leave policy 2024');
    expect(answerChoiceName({ id: 'o2', recordId: 'rec-b' }, MAPS)).toBeNull();
    expect(answerChoiceName({ id: 'o3' }, MAPS)).toBeNull();
    expect(answerChoiceMessage('Pick another', 'Option 2')).toBe('Pick another: Option 2');
  });
});
