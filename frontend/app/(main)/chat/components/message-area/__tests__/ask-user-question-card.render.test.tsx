import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { Theme } from '@radix-ui/themes';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import type { AskUserQuestionPayload } from '../../../types';

vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));

import { AskUserQuestionCard, questionCardStyle } from '../ask-user-question-card';

const project = {
  uuid: 'q-project',
  question: 'Which project should the bug go in?',
  header: 'Project',
  multiSelect: false,
  options: [
    // `recommended` is what cards saved before it was removed still carry.
    { id: 'plat', label: 'PLAT', isUserInput: false, description: 'Platform team board', recommended: true },
    { id: 'web', label: 'WEB', isUserInput: false, description: 'Web app board' },
  ],
};
const labels = {
  uuid: 'q-labels',
  question: 'Which labels apply?',
  multiSelect: true,
  options: [
    { id: 'bug', label: 'bug', isUserInput: false },
    { id: 'ui', label: 'ui', isUserInput: false },
  ],
};

function payload(overrides: Partial<AskUserQuestionPayload> = {}): AskUserQuestionPayload {
  return { name: 'ask_user_question', userIntent: 'You asked me to file a bug.', questions: [project, labels], ...overrides };
}

describe('AskUserQuestionCard', () => {
  beforeEach(() => installBrowserShims());
  afterEach(() => cleanup());

  it('shows the header, the kind of choice and what each option does, and no recommended mark', () => {
    renderInTheme(<AskUserQuestionCard payload={payload()} initialAnswers={{}} status="pending" />);

    expect(screen.getByText('Project')).toBeTruthy();
    expect(screen.getByText('Select one')).toBeTruthy();
    expect(screen.queryByText('Recommended')).toBeNull();
    expect(screen.getByText('Platform team board')).toBeTruthy();
    expect(screen.getByText('Web app board')).toBeTruthy();
  });

  it('labels the choices with the question so a screen reader announces it', () => {
    renderInTheme(<AskUserQuestionCard payload={payload()} initialAnswers={{}} status="pending" />);

    const group = screen.getByRole('radiogroup');
    const heading = screen.getByRole('heading', { name: /Which project should the bug go in\?/ });
    expect(group.getAttribute('aria-labelledby')).toBe(heading.id);
  });

  it('"Skip all" sends every unanswered question as no preference in one submit', () => {
    const onSubmit = vi.fn();
    renderInTheme(
      <AskUserQuestionCard payload={payload()} initialAnswers={{}} status="pending" onSubmit={onSubmit} />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Skip all' }));

    expect(onSubmit).toHaveBeenCalledTimes(1);
    const [message, answers] = onSubmit.mock.calls[0];
    expect(message).toBe(
      'User selections:\n'
      + '1. "Which project should the bug go in?" → [No preference]\n'
      + '2. "Which labels apply?" → [No preference]',
    );
    expect(answers['q-project'].selectedOptionIds).toEqual(['__no_preference__']);
    expect(answers['q-labels'].selectedOptionIds).toEqual(['__no_preference__']);
  });

  it('"Skip all" keeps an answer already picked', () => {
    const onSubmit = vi.fn();
    const picked = { 'q-project': { questionUuid: 'q-project', selectedOptionIds: ['web'], userInputs: {} } };
    renderInTheme(
      <AskUserQuestionCard payload={payload()} initialAnswers={picked} status="pending" onSubmit={onSubmit} />,
    );

    fireEvent.click(screen.getByRole('button', { name: 'Skip all' }));

    expect(onSubmit.mock.calls[0][0]).toContain('1. "Which project should the bug go in?" → WEB');
    expect(onSubmit.mock.calls[0][0]).toContain('2. "Which labels apply?" → [No preference]');
  });

  it('offers no "Skip all" for a single question, where Skip already sends it', () => {
    renderInTheme(
      <AskUserQuestionCard payload={payload({ questions: [project] })} initialAnswers={{}} status="pending" />,
    );

    expect(screen.queryByRole('button', { name: 'Skip all' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Skip' })).toBeTruthy();
  });

  it('a card past its expiry is read-only and says to reply in the chat', () => {
    renderInTheme(
      <AskUserQuestionCard
        payload={payload({ expiresAt: new Date(Date.now() - 60_000).toISOString() })}
        initialAnswers={{}}
        status="pending"
      />,
    );

    expect(screen.getByText('This question has expired. Reply in the chat to continue.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Submit' })).toBeNull();
    expect(screen.queryByRole('radiogroup')).toBeNull();
  });

  // Nothing else draws the card again when its time runs out, so it kept a
  // Submit that could only fail.
  it('turns read-only by itself the moment its time runs out', () => {
    vi.useFakeTimers();
    try {
      renderInTheme(
        <AskUserQuestionCard
          payload={payload({ questions: [project], expiresAt: new Date(Date.now() + 60_000).toISOString() })}
          initialAnswers={{}}
          status="pending"
        />,
      );
      // A second at a time, as a page lives it: it draws again after each timer.
      const pass = (ms: number) => {
        for (let gone = 0; gone < ms; gone += 1_000) {
          act(() => {
            vi.advanceTimersByTime(1_000);
          });
        }
      };
      pass(59_000);
      expect(screen.getByRole('button', { name: 'Submit' })).toBeTruthy();

      pass(1_000);
      expect(screen.getByText('This question has expired. Reply in the chat to continue.')).toBeTruthy();
      expect(screen.queryByRole('button', { name: 'Submit' })).toBeNull();
      expect(screen.queryByRole('radiogroup')).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('waits for nothing when no time runs out: a card with no time on it, an answered one, or an expired one', () => {
    vi.useFakeTimers();
    try {
      const later = new Date(Date.now() + 60_000).toISOString();
      const earlier = new Date(Date.now() - 60_000).toISOString();
      renderInTheme(<AskUserQuestionCard payload={payload()} initialAnswers={{}} status="pending" />);
      renderInTheme(<AskUserQuestionCard payload={payload({ expiresAt: later })} initialAnswers={{}} status="persisted" />);
      renderInTheme(<AskUserQuestionCard payload={payload({ expiresAt: earlier })} initialAnswers={{}} status="pending" />);
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  const allAnswered = {
    'q-project': { questionUuid: 'q-project', selectedOptionIds: ['plat'], userInputs: {} },
    'q-labels': { questionUuid: 'q-labels', selectedOptionIds: ['bug'], userInputs: {} },
  };

  it('opens on the last question when every one is answered, as a card with a reply waiting does', () => {
    renderInTheme(<AskUserQuestionCard payload={payload()} initialAnswers={allAnswered} status="pending" />);

    expect(screen.getByText(/Which labels apply\?/)).toBeTruthy();
  });

  it('opens on the question asked for, even when every one is answered', () => {
    renderInTheme(
      <AskUserQuestionCard payload={payload()} initialAnswers={allAnswered} status="pending" initialStep={0} />,
    );

    expect(screen.getByText(/Which project should the bug go in\?/)).toBeTruthy();
    expect(screen.queryByText(/Which labels apply\?/)).toBeNull();
  });

  it('a card that has not expired yet can still be answered', () => {
    renderInTheme(
      <AskUserQuestionCard
        payload={payload({ expiresAt: new Date(Date.now() + 60_000).toISOString() })}
        initialAnswers={{}}
        status="pending"
      />,
    );

    expect(screen.getByRole('radiogroup')).toBeTruthy();
  });

  it('a card answered by a typed message shows that, without controls', () => {
    renderInTheme(
      <AskUserQuestionCard payload={payload({ repliedInChat: true })} initialAnswers={{}} status="persisted" />,
    );

    expect(screen.getByText('You replied in the chat.')).toBeTruthy();
    expect(screen.queryByRole('button', { name: 'Submit' })).toBeNull();
  });

  it('shows markup from the model as text, never as HTML', () => {
    const hostile = '<img src=x onerror="window.__pwned=1">';
    const { container } = renderInTheme(
      <AskUserQuestionCard
        payload={payload({
          userIntent: hostile,
          questions: [{
            ...project,
            header: '<b>bold</b>',
            options: [{ id: 'x', label: hostile, isUserInput: false, description: '<script>1</script>' }, project.options[1]],
          }],
        })}
        initialAnswers={{}}
        status="pending"
      />,
    );

    expect(container.querySelector('img')).toBeNull();
    expect(container.querySelector('script')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
    expect(screen.getAllByText(hostile).length).toBeGreaterThan(0);
  });

  it('caps a typed answer at 1000 characters', () => {
    const typed = {
      ...project,
      options: [...project.options, { id: 'key', label: 'Enter a project key', isUserInput: true }],
    };
    renderInTheme(
      <AskUserQuestionCard payload={payload({ questions: [typed] })} initialAnswers={{}} status="pending" />,
    );

    fireEvent.click(screen.getByText('Enter a project key'));

    expect(screen.getByRole('textbox').getAttribute('maxlength')).toBe('1000');
  });

  it('gives every button in the action row the same size (44 px only on touch screens), centred on one line', () => {
    renderInTheme(<AskUserQuestionCard payload={payload()} initialAnswers={{}} status="pending" active onSubmit={vi.fn()} />);

    const names = ['Back', 'Skip all', 'Skip', 'Next'];
    for (const name of names) {
      const button = screen.getByRole('button', { name });
      expect(button.classList.contains('touch-size'), name).toBe(true);
      expect(button.style.minHeight, name).toBe('');
    }
    const actions = screen.getByTestId('ask-card-actions');
    expect(actions.className).toContain('rt-r-ai-center');
    expect(Array.from(actions.querySelectorAll('button')).map((b) => b.textContent)).toEqual(['Skip all', 'Skip', 'Next']);
  });

  it('has one neutral outline, drawn inside its box: no amber ring, active or not', () => {
    const { rerender } = renderInTheme(<AskUserQuestionCard payload={payload()} initialAnswers={{}} status="pending" active />);
    const card = screen.getByTestId('question-card');
    // A ring is drawn outside the box, where the timeline's column clipped its right edge; the card is not amber.
    expect(card.style.boxShadow).toBe('');
    expect(card.getAttribute('style') ?? '').not.toMatch(/amber/);
    expect(card.style.backgroundColor).toBe(questionCardStyle(true).backgroundColor);
    expect(card.style.borderStyle).toBe('');
    expect(card.style.borderRadius).toBe('');

    rerender(<Theme><AskUserQuestionCard payload={payload()} initialAnswers={{}} status="pending" /></Theme>);
    expect(card.style.boxShadow).toBe('');
    expect(card.style.backgroundColor).toBe(questionCardStyle(false).backgroundColor);
  });
});
