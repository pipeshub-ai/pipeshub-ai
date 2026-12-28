/**
 * A question the run's own rule refused (the look-first rule, a card limit) never reached the person: the worker
 * presents it as blocked, as the legacy loop's TOOL_BLOCKED does. The chat draws no row for it, the steps' header
 * does not count it, and the question card sits under the call that asked it. A question that failed to run still
 * reads failed. An ask row shows its question, never the call's raw arguments, and the open question card has a
 * neutral frame drawn inside its own box.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, fireEvent, screen, within } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useChatStore } from '@/chat/store';
import { questionAnchor } from '@/chat/interactions';
import { askedQuestionOf } from '@/chat/utils/tool-display';
import type { MessagePart } from '@/chat/types';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: {} }));
vi.mock('../../../streaming', () => ({ streamMessageForSlot: vi.fn() }));

import { ChatResponse } from '../chat-response';
import { buildActivitySummary } from '../agent-activity';
import i18n from '@/lib/i18n/config';

const ASK = 'internaltools__ask_user_question';
const askArgs = (intent: string) =>
  JSON.stringify({
    user_intent: intent,
    questions: [{ question: 'Which topic would you like help with?', options: [{ label: 'Data sync' }, { label: 'Billing' }] }],
  });
const card = {
  name: 'ask_user_question',
  userIntent: 'You asked me to ask you first which topic you want help with.',
  questions: [{ uuid: 'q1', question: 'Which topic would you like help with?', options: [{ id: 'o1', label: 'Data sync' }, { id: 'o2', label: 'Billing' }] }],
};

const narration = (content: string) => ({ type: 'text', content, settled: true });
// The look-first rule's refusal: the worker presents it blocked; the saved part keeps the outcome's code.
const refusedAsk = {
  type: 'tool_call',
  toolCallId: 'ask-refused',
  toolName: ASK,
  status: 'blocked',
  errorCode: 'failed',
  args: askArgs('You want to choose the topic before I proceed.'),
};
const search = { type: 'tool_call', toolCallId: 'search-1', toolName: 'knowledgegraph__search', status: 'completed' };
const realAsk = { type: 'tool_call', toolCallId: 'ask-real', toolName: ASK, status: 'completed', args: askArgs(card.userIntent) };

const parts = (...p: object[]) => p as unknown as MessagePart[];

function renderRow(props: Partial<React.ComponentProps<typeof ChatResponse>> = {}) {
  return renderInTheme(<ChatResponse question="Ask me first" answer="" messageId="msg-1" isLastMessage {...props} />);
}

function openCard() {
  const store = useChatStore.getState();
  const slotId = store.createSlot('conv-1');
  store.updateSlot(slotId, {
    isOwner: true,
    pendingAskUserQuestion: { assistantMessageId: 'msg-1', payload: card as never, answers: {}, status: 'pending' },
  });
  store.setActiveSlot(slotId);
}

const precedes = (a: Node, b: Node): boolean => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
// A question's row: its call (`ask-row`), or the answered question drawn as its row (`trail-question`).
const askRows = () => [...screen.queryAllByTestId('ask-row'), ...screen.queryAllByTestId('trail-question')];

beforeEach(() => {
  installBrowserShims();
});

afterEach(() => {
  cleanup();
  useChatStore.setState({ activeSlotId: null, slots: {} });
});

describe('a question the look-first rule refused', () => {
  it('LF-1: draws no row and no failure; the question card sits under the call that asked it', () => {
    openCard();
    renderRow({ persistedParts: parts(narration('Looking first'), refusedAsk, search, narration('Found it'), realAsk) });

    expect(screen.queryByText(/question failed/i)).toBeNull();
    expect(screen.queryByTestId('tool-failure')).toBeNull();
    const shown = screen.getByTestId('interaction');
    // The card is the real ask's: below what the run did after the refusal, never above it.
    expect(precedes(screen.getByText('Found it'), shown)).toBe(true);
    expect(askRows()).toHaveLength(1);
  });

  it('LF-2: the steps header does not count it', () => {
    const summary = buildActivitySummary(parts(refusedAsk, search, realAsk), i18n.t.bind(i18n));
    expect(summary).toContain('Asked you a question');
    expect(summary).not.toMatch(/Asked you a question \(\d\)/);
    // Two real asks are still two.
    expect(buildActivitySummary(parts(realAsk, search, { ...realAsk, toolCallId: 'ask-2' }), i18n.t.bind(i18n))).toContain(
      'Asked you a question (2)',
    );
  });

  it('LF-3: the question anchors on the call that asked it, never the refused one', () => {
    expect(questionAnchor(parts(refusedAsk, search, realAsk))).toBe('ask-real');
    // A later question in the same reply anchors on its own call (the reply's card is its latest question).
    expect(questionAnchor(parts(realAsk, search, refusedAsk, { ...realAsk, toolCallId: 'ask-2' }))).toBe('ask-2');
    // A call that failed to run asked nothing: the card is the earlier call's.
    expect(questionAnchor(parts(realAsk, { ...realAsk, toolCallId: 'ask-x', status: 'failed' }))).toBe('ask-real');
  });

  it('LF-4: one row per question the person was asked', () => {
    renderRow({
      persistedAskUserQuestion: card as never,
      persistedAskUserQuestionAnswers: { q1: { questionUuid: 'q1', selectedOptionIds: ['o1'], userInputs: {} } } as never,
      persistedParts: parts(refusedAsk, search, realAsk, { type: 'text', content: 'Data sync it is.', isFinal: true }),
    });
    expect(askRows()).toHaveLength(1);
    expect(document.body.textContent).not.toContain('You want to choose the topic before I proceed.');
  });
});

describe('a question that failed to run', () => {
  it('LF-5: still reads failed', () => {
    renderRow({ persistedParts: parts({ ...realAsk, status: 'failed', errorCode: 'failed' }, search) });
    expect(screen.getByTestId('tool-failure').textContent).toMatch(/failed/);
  });
});

describe('an ask row', () => {
  it('LF-6: expanded, shows the question it asked, never the raw arguments', () => {
    openCard();
    renderRow({ persistedParts: parts(search, realAsk) });
    const row = screen.getByTestId('ask-row');
    fireEvent.click(within(row).getByRole('button'));
    expect(row.textContent).toContain('Which topic would you like help with?');
    expect(row.textContent).not.toMatch(/user_intent|Arguments|\[1 item\]/);
  });

  it('LF-7: a row whose arguments cannot be read shows nothing raw either', () => {
    renderRow({ persistedParts: parts({ ...realAsk, args: '{"user_intent": "cut sh' }, search) });
    const row = screen.getByTestId('ask-row');
    expect(row.textContent).not.toMatch(/user_intent|Arguments/);
    expect(within(row).queryByRole('button')).toBeNull();
  });
});

describe('the open question card', () => {
  it('LF-8: has a neutral frame inside its box: no amber ring drawn outside it', () => {
    openCard();
    renderRow({ persistedParts: parts(search, realAsk) });
    const active = document.querySelector<HTMLElement>('[data-interaction-active="true"]');
    expect(active).not.toBeNull();
    const style = active!.getAttribute('style') ?? '';
    expect(style).not.toMatch(/amber/);
    expect(active!.style.boxShadow).toBe('');
    // Nothing widens it past its column.
    expect(active!.style.width).toBe('');
    expect(active!.style.marginLeft).toBe('');
    expect(active!.style.marginRight).toBe('');
  });
});

describe('a reply that asked three times (run 820691f5 on :4995)', () => {
  it('LF-9: the pending card sits at the call that asked it, at the end; the answered ask keeps its place', () => {
    const topic = {
      name: 'ask_user_question',
      userIntent: 'You asked me to ask you first which topic you want help with.',
      questions: [{ uuid: 't1', question: 'Which topic would you like help with?', options: [{ id: 'd', label: 'Data sync' }] }],
    };
    const detail = {
      name: 'ask_user_question',
      userIntent: 'You chose data sync. I found guidance, but I still need to know which part you want help with.',
      questions: [{ uuid: 'd1', question: 'What do you need help with regarding data sync?', options: [{ id: 'x', label: 'Describe the issue' }] }],
    };
    const detailArgs = JSON.stringify({ user_intent: detail.userIntent, questions: [{ question: detail.questions[0].question }] });
    const ask1 = {
      type: 'tool_call',
      toolCallId: 'ask-1',
      toolName: ASK,
      status: 'completed',
      args: JSON.stringify({ user_intent: topic.userIntent, questions: [{ question: topic.questions[0].question }] }),
      question: { payload: topic, answers: { t1: { questionUuid: 't1', selectedOptionIds: ['d'], userInputs: {} } } },
    };
    // Ask #2 failed after 48s; the resumed run's rule refused it again.
    const ask2 = { type: 'tool_call', toolCallId: 'ask-2', toolName: ASK, status: 'failed', errorCode: 'failed', args: detailArgs };
    const ask2Again = { type: 'tool_call', toolCallId: 'ask-2b', toolName: ASK, status: 'blocked', errorCode: 'failed', args: detailArgs };
    const ask3 = { type: 'tool_call', toolCallId: 'ask-3', toolName: ASK, status: 'completed', args: detailArgs };
    const store = useChatStore.getState();
    const slotId = store.createSlot('conv-1');
    store.updateSlot(slotId, {
      isOwner: true,
      pendingAskUserQuestion: { assistantMessageId: 'msg-1', payload: detail as never, answers: {}, status: 'pending' },
    });
    store.setActiveSlot(slotId);

    renderRow({
      persistedParts: parts(
        ask1,
        narration('Got it—data sync.'),
        ask2,
        ask2Again,
        narration('I will check the available data-sync guidance first.'),
        search,
        ask3,
      ),
    });

    const answered = screen.getByTestId('trail-question');
    const gotIt = screen.getByText('Got it—data sync.');
    const checking = screen.getByText('I will check the available data-sync guidance first.');
    const card = screen.getByTestId('interaction');
    const rows = screen.getAllByTestId('ask-row');
    const lastRow = rows[rows.length - 1];

    // Ask #1 is drawn as its answered question, in its own place.
    expect(answered.textContent).toContain('Which topic would you like help with?');
    expect(answered.textContent).toContain('Data sync');
    expect(precedes(answered, gotIt)).toBe(true);
    // The card is ask #3's: after everything the run did before it, right under its row.
    expect(card.textContent).toContain('What do you need help with regarding data sync?');
    expect(precedes(gotIt, card)).toBe(true);
    expect(precedes(checking, card)).toBe(true);
    expect(precedes(lastRow, card)).toBe(true);
    // Rows: ask #2 (failed, still shown), ask #3; the refused retry is not a row.
    expect(rows).toHaveLength(2);
    expect(screen.getAllByTestId('tool-failure')).toHaveLength(1);
    // The steps header counts the three asks the person could see.
    expect(document.body.textContent).toContain('Asked you a question (3)');
  });
});

describe('an ask row whose arguments the card cannot draw', () => {
  it('LF-12: options that are not a list of words or option objects keep the row shut, and nothing throws', () => {
    for (const options of ['bad', [null], [['nested']], 7]) {
      const bad = { ...realAsk, toolCallId: 'ask-bad', args: JSON.stringify({ questions: [{ question: 'Which?', options }] }) };
      expect(askedQuestionOf(bad as unknown as MessagePart)).toBeNull();
      renderRow({ persistedParts: parts(search, bad, { type: 'text', content: 'Done.', isFinal: true }) });
      for (const row of screen.getAllByTestId('ask-row')) expect(within(row).queryByRole('button')).toBeNull();
      expect(screen.queryByTestId('ask-row-question')).toBeNull();
      cleanup();
    }
    // Words and option objects still read.
    const good = { ...realAsk, args: JSON.stringify({ questions: [{ question: 'Which?', options: ['A', { label: 'B' }] }] }) };
    expect(askedQuestionOf(good as unknown as MessagePart)?.questions[0]?.question).toBe('Which?');
  });
});

describe('the jira-agent repro: a refused ask, two searches, then the asked and answered question', () => {
  // Conv 6b1a5e38…: the look-first rule refused the first ask (the agent had not searched Jira), it searched twice,
  // then asked; the person answered "Do not create".
  const jiraQuestion = {
    user_intent: 'Confirm before creating the issue.',
    questions: [{ question: 'Should I create the Jira issue?', options: [{ label: 'Create it' }, { label: 'Do not create' }] }],
  };
  const jiraCard = {
    name: 'ask_user_question',
    userIntent: jiraQuestion.user_intent,
    questions: [
      { uuid: 'q1', question: 'Should I create the Jira issue?', options: [{ id: 'o1', label: 'Create it' }, { id: 'o2', label: 'Do not create' }] },
    ],
  };
  const jiraSearch = (id: string) => ({ type: 'tool_call', toolCallId: id, toolName: 'jira__search_issues', status: 'completed' });
  const answered = { type: 'tool_call', toolCallId: 'call_Xj8hAnlFKiHkU3qkgzarPCa9', toolName: ASK, status: 'completed', args: JSON.stringify(jiraQuestion) };
  // As the worker now saves it (legacy's TOOL_BLOCKED): blocked, the rule's reason as preview, no code.
  const refused = {
    type: 'tool_call',
    toolCallId: 'call_e1UdSzGKah6WxFi8M5ztGLGv',
    toolName: ASK,
    status: 'blocked',
    resultPreview: 'Not asked yet: you have tools that may already answer this.',
    args: JSON.stringify(jiraQuestion),
  };
  // As a build without the worker fix saved it.
  const savedFailed = { ...refused, status: 'failed', errorCode: 'failed', resultPreview: '' };
  const steps = (first: object) =>
    parts(first, jiraSearch('s1'), jiraSearch('s2'), answered, { type: 'text', content: 'OK, I will not create it.', isFinal: true });
  const renderAnswered = (first: object) =>
    renderRow({
      question: 'Create a Jira issue for the sync bug',
      persistedAskUserQuestion: jiraCard as never,
      persistedAskUserQuestionAnswers: { q1: { questionUuid: 'q1', selectedOptionIds: ['o2'], userInputs: {} } } as never,
      persistedParts: steps(first),
    });

  it('LF-10: no red line, no row for the refusal, one receipt under the answered ask, and the header counts one question', () => {
    renderAnswered(refused);
    expect(screen.queryByText(/question failed/i)).toBeNull();
    expect(screen.queryByTestId('tool-failure')).toBeNull();
    // Hidden, not folded: no "looked things up first" step either.
    expect(screen.queryByText(/looked things up first/i)).toBeNull();
    expect(askRows()).toHaveLength(1);
    const receipts = screen.getAllByTestId('interaction-receipt');
    expect(receipts).toHaveLength(1);
    expect(receipts[0]!.textContent).toContain('Do not create');
    // On the answered ask's step: after the searches and after its own row.
    expect(precedes(screen.getAllByText('Search issues')[1]!, receipts[0]!)).toBe(true);
    expect(precedes(askRows()[0]!, receipts[0]!)).toBe(true);
    expect(document.body.textContent!.match(/Do not create/g)).toHaveLength(1);
    const summary = buildActivitySummary(steps(refused), i18n.t.bind(i18n));
    expect(summary).toContain('Asked you a question');
    expect(summary).not.toMatch(/Asked you a question \(\d\)/);
  });

  it('LF-11: a conversation saved before the worker fix still puts the receipt on the answered ask, not the failed row', () => {
    renderAnswered(savedFailed);
    const receipts = screen.getAllByTestId('interaction-receipt');
    expect(receipts).toHaveLength(1);
    const [failedRow, answeredRow] = screen.getAllByTestId('ask-row');
    // The receipt follows the answered ask, never the failed attempt above the searches.
    expect(precedes(screen.getAllByText('Search issues')[1]!, receipts[0]!)).toBe(true);
    expect(precedes(answeredRow!, receipts[0]!)).toBe(true);
    expect(failedRow!.contains(receipts[0]!)).toBe(false);
    expect(document.body.textContent!.match(/Do not create/g)).toHaveLength(1);
  });
});
