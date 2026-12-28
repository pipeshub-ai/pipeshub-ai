/**
 * UXINT-1/2/5 in the answer itself: each card sits under the timeline row that raised it, in the order the run
 * asked (DOM order == journal order), live and saved alike; the question asked first stays above the approvals of
 * its answer's run; one card is active, the next waits; the header counts them. A question passed over by a new
 * message is Skipped; a paused run says so; a shared viewer sees "waiting for the owner"; a steer shows queued.
 */
import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Theme } from '@radix-ui/themes';
import '@/lib/__tests__/test-i18n';
import type { AskUserQuestionPayload, MessagePart, PendingApproval } from '@/chat/types';

// MessageActions forks through the app router (main #4225); these tests render no router.
vi.mock('next/navigation', async (importOriginal) => ({
  ...(await importOriginal<typeof import('next/navigation')>()),
  useRouter: () => ({ push: vi.fn(), replace: vi.fn(), prefetch: vi.fn(), back: vi.fn(), forward: vi.fn(), refresh: vi.fn() }),
}));
vi.mock('@/app/components/ui/lottie-loader', () => ({ LottieLoader: () => <div role="status">Loading</div> }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/lib/api', async () => ({
  ...(await vi.importActual<object>('@/lib/api')),
  apiClient: { get: vi.fn(() => new Promise(() => {})), post: vi.fn(() => new Promise(() => {})) },
}));

import { ChatResponse } from '../chat-response';
import { buildCitationMapsFromStreaming } from '../response-tabs/citations';
import { useChatStore } from '@/chat/store';
import { useFeatureFlagsStore } from '@/lib/store/feature-flags-store';

const initialChat = useChatStore.getState();
const RUN = 'run-x';
const RUN2 = 'run-y';
const ASK: AskUserQuestionPayload = {
  name: 'ask_user_question',
  questions: [{ uuid: 'q1', question: 'Which set of wonders should I draw?', multiSelect: false, options: [{ id: 'a', label: 'Ancient seven', isUserInput: false }, { id: 'b', label: 'New seven (2007)', isUserInput: false }] }],
};
const tool = (id: string, displayName: string, run = RUN, status: MessagePart['status'] = 'completed'): MessagePart => ({
  type: 'tool_call',
  toolCallId: id,
  toolName: 'e2esaas__create_ticket',
  displayName,
  status,
  runId: run,
});
/** Narration between calls keeps each call its own row (consecutive calls fold into one row). */
const say = (content: string): MessagePart => ({ type: 'text', content, settled: true, runId: RUN });
const approval = (id: string, over: Partial<PendingApproval> = {}): PendingApproval => ({
  interactionId: `ix.approve.${id}`,
  toolCallId: id,
  toolName: 'e2esaas__create_ticket',
  displayName: 'E2Esaas · create_ticket',
  args: JSON.stringify({ title: `ticket ${id}` }),
  argsSummary: null,
  status: 'pending',
  errorCode: null,
  runId: RUN,
  reason: { rule: 'writes', layer: 'org', sources: [], moreSources: 0, conversationGrant: false },
  ...over,
});

function slot(patch: Record<string, unknown> = {}) {
  const store = useChatStore.getState();
  const slotId = store.createSlot('conv-1');
  store.updateSlot(slotId, { isInitialized: true, threadAgentId: 'agent-1', isOwner: true, ...patch });
  store.setActiveSlot(slotId);
  return slotId;
}

function renderAnswer(props: Partial<React.ComponentProps<typeof ChatResponse>>) {
  return render(
    <Theme>
      <ChatResponse question="Can we create picture of all 7 wonders and then create pptx" answer="" messageId="m1" runId={RUN} isLastMessage {...props} />
    </Theme>,
  );
}

const before = (a: Element, b: Element) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

beforeEach(() => {
  useChatStore.setState(initialChat, true);
  useFeatureFlagsStore.setState({ flags: {} });
});
afterEach(() => cleanup());

describe('UXINT-1: a card sits under the row that asked it, in journal order', () => {
  it('UXA-1: live, the card is between its own row and the next one; one is active, the next waits', () => {
    slot({ isStreaming: true, pendingApprovals: [approval('c2', { seq: 20, afterTurns: 2 }), approval('c3', { seq: 30, afterTurns: 3, toolName: 'jira__create_issue' })] });
    renderAnswer({
      isStreaming: true,
      streamingParts: [tool('c1', 'Searched tickets'), say('Filing A.'), tool('c2', 'Ticket A', RUN, 'awaiting_approval'), say('Filing B.'), tool('c3', 'Ticket B', RUN, 'awaiting_approval')],
    });
    const [first, second] = screen.getAllByTestId('interaction');
    expect(before(screen.getByText('Ticket A'), first)).toBe(true);
    expect(before(first, screen.getByText('Ticket B'))).toBe(true);
    expect(before(screen.getByText('Ticket B'), second)).toBe(true);
    expect([first.getAttribute('data-state'), second.getAttribute('data-state')]).toEqual(['active', 'queued']);
    expect(screen.getAllByTestId('approval-card')).toHaveLength(1);
    expect(screen.getByTestId('interaction-waiting-count').textContent).toBe('2 waiting for you');
  });

  it('UXA-2: saved, the decided card is a receipt at the same place; no full card is left behind', () => {
    slot();
    renderAnswer({
      persistedParts: [
        tool('c1', 'Searched tickets'),
        say('Filing A.'),
        tool('c2', 'Ticket A'),
        { type: 'approval', interactionId: 'ix.approve.c2', toolCallId: 'c2', toolName: 'e2esaas__create_ticket', args: '{}', status: 'approved', runId: RUN, seq: 20, afterTurns: 2 },
        say('Filing B.'),
        tool('c3', 'Ticket B'),
      ],
    });
    const receipt = screen.getByTestId('interaction-receipt');
    expect(receipt.textContent).toBe('checkCreate ticket in E2esaas · Allowed once by you');
    expect(before(screen.getByText('Ticket A'), receipt)).toBe(true);
    expect(before(receipt, screen.getByText('Ticket B'))).toBe(true);
    expect(screen.queryByTestId('approval-card')).toBeNull();
  });

  it('UXA-2b: calls that fold into one row (a batch) carry their one card under that row', () => {
    slot({ isStreaming: true, pendingApprovals: [0, 1, 2].map((i) => approval(`t4.${i}`, { seq: 40 + i, afterTurns: 4, toolName: 'web__web_search', displayName: 'Web · web_search' })) });
    renderAnswer({ isStreaming: true, streamingParts: [say('Searching.'), ...[0, 1, 2].map((i) => ({ ...tool(`t4.${i}`, 'Web search', RUN, 'awaiting_approval'), toolName: 'web__web_search' }))] });
    expect(screen.getAllByTestId('interaction')).toHaveLength(1);
    expect(screen.getByRole('region', { name: 'Search the web 3 times?' })).toBeTruthy();
    // WP-71: the header counts the calls waiting, the same number the card's "Allow all 3" decides.
    expect(screen.getByRole('button', { name: /Allow all 3/ })).toBeTruthy();
    expect(screen.getByTestId('interaction-waiting-count').textContent).toBe('3 waiting for you');
  });

  it('UXA-3: the question asked first stays above the approvals its answer’s run asked (the owner’s 7-wonders order)', () => {
    slot({
      isStreaming: true,
      pendingApprovals: [approval('r2c1', { runId: RUN2, seq: 9, afterTurns: 1 })],
      pendingAskUserQuestion: { assistantMessageId: 'm1', payload: ASK, answers: { q1: { questionUuid: 'q1', selectedOptionIds: ['a'], userInputs: {} } }, status: 'submitted' },
    });
    renderAnswer({
      isStreaming: true,
      streamingParts: [
        { type: 'tool_call', toolCallId: 'ask-1', toolName: 'internaltools__ask_user_question', status: 'completed', runId: RUN },
        tool('r2c1', 'Wonder 1', RUN2, 'awaiting_approval'),
      ],
    });
    const [question, card] = screen.getAllByTestId('interaction');
    expect(question.textContent).toBe('checkYou answered: Ancient seven');
    expect(before(question, card)).toBe(true);
    expect(card.getAttribute('data-state')).toBe('active');
  });
});

describe('UXINT-5: waiting states', () => {
  it('UXW-1: a question the person moved past is Skipped, not a live card', () => {
    slot();
    renderAnswer({ isLastMessage: false, persistedAskUserQuestion: ASK, persistedParts: [{ type: 'tool_call', toolCallId: 'ask-1', toolName: 'internaltools__ask_user_question', status: 'completed', runId: RUN }] });
    expect(screen.getByTestId('interaction-receipt').textContent).toBe('removeSkipped (you sent a new message)');
    expect(screen.queryByRole('radio')).toBeNull();
  });

  it('UXW-2: a run paused on its card says so in the header instead of a running time', () => {
    slot({ isStreaming: true, interactionWaiting: { count: 1, paused: true }, pendingApprovals: [approval('c2', { seq: 20, afterTurns: 2 })] });
    renderAnswer({ isStreaming: true, streamingParts: [tool('c2', 'Ticket A', RUN, 'awaiting_approval')], createdAt: new Date(Date.now() - 200_000).toISOString() });
    expect(screen.getByTestId('activity-summary').textContent).toContain('Paused, waiting for you');
    expect(screen.getByTestId('interaction-paused')).toBeTruthy();
    expect(screen.getByRole('button', { name: /^Allow once: / })).toBeTruthy();
  });

  it('UXW-3: a shared viewer sees that the run waits on its owner, and no card', () => {
    slot({ isStreaming: true, isOwner: false, interactionWaiting: { count: 2, paused: false } });
    renderAnswer({ isStreaming: true, streamingParts: [tool('c2', 'Ticket A', RUN, 'awaiting_approval')] });
    expect(screen.getByTestId('interaction-waiting-owner').textContent).toContain("Waiting for the conversation's owner to decide on 2 steps");
    expect(screen.queryAllByRole('button', { name: /Allow|Deny/ })).toEqual([]);
  });

  it("UXW-3b: a shared viewer of a run waiting on its owner's card sees no 'Thinking…', only that it waits", () => {
    // What a reader's stream carries: no step and no text, a status line, and the waiting count.
    slot({
      isStreaming: true,
      isOwner: false,
      interactionWaiting: { count: 1, paused: false },
      currentStatusMessage: { id: 's', status: 'processing', message: 'Thinking…', timestamp: '' },
    });
    renderAnswer({ isStreaming: true, streamingParts: [], currentStatusMessage: { id: 's', status: 'processing', message: 'Thinking…', timestamp: '' } })
    expect(screen.getByTestId('interaction-waiting-owner')).toBeTruthy();
    expect(document.body.textContent).not.toContain('Thinking');
  });

  it("UXW-3d: the chat's owner watching a run someone else asked, waiting on that person's card, sees no 'Thinking…'", async () => {
    const { useAuthStore } = await import('@/config');
    const before = useAuthStore.getState().user;
    useAuthStore.setState({ user: { id: 'owner-1', email: 'owner@example.com' } as never });
    try {
      slot({
        isStreaming: true,
        isOwner: true,
        interactionWaiting: { count: 1, paused: false },
        rawMessages: [{ _id: 'q1', messageType: 'user_query', content: 'editor asks', senderId: 'editor-1' }],
      });
      const pair = { key: 'live', question: 'q', answer: '', citationMaps: {}, isStreaming: true } as never;
      renderAnswer({ isStreaming: true, streamingParts: [], pair, currentStatusMessage: { id: 's', status: 'processing', message: 'Thinking…', timestamp: '' } });
      expect(document.body.textContent).not.toContain('Thinking');
      // The line says the owner decides: not for the owner.
      expect(screen.queryByTestId('interaction-waiting-owner')).toBeNull();
    } finally {
      useAuthStore.setState({ user: before });
    }
  });

  it('UXW-3e: someone the chat is shared with, watching their own run wait on their card, is not told it waits on the owner', async () => {
    const { useAuthStore } = await import('@/config');
    const before = useAuthStore.getState().user;
    useAuthStore.setState({ user: { id: 'editor-1', email: 'editor@example.com' } as never });
    try {
      slot({
        isStreaming: true,
        isOwner: false,
        interactionWaiting: { count: 1, paused: false },
        rawMessages: [{ _id: 'q1', messageType: 'user_query', content: 'editor asks', senderId: 'editor-1' }],
      });
      const pair = { key: 'live', question: 'q', answer: '', citationMaps: {}, isStreaming: true } as never;
      renderAnswer({ isStreaming: true, streamingParts: [], pair });
      expect(screen.queryByTestId('interaction-waiting-owner')).toBeNull();
    } finally {
      useAuthStore.setState({ user: before });
    }
  });

  it('UXW-3c: once the run no longer waits, or for its owner, the status line is as before', () => {
    slot({ isStreaming: true, isOwner: false, interactionWaiting: { count: 0, paused: false } });
    renderAnswer({ isStreaming: true, streamingParts: [] });
    expect(document.body.textContent).toContain('Thinking');
  });

  it('UXW-4: a message sent while a card waits shows queued, until the run reads it', () => {
    slot({ isStreaming: true, queuedSteers: [{ messageSeq: 41, text: 'Call it uxint renamed' }], pendingApprovals: [approval('c2', { seq: 20, afterTurns: 2 })] });
    const parts = [tool('c2', 'Ticket A', RUN, 'awaiting_approval')];
    const view = renderAnswer({ isStreaming: true, streamingParts: parts });
    expect(screen.getByTestId('steering-queued').textContent).toContain('Call it uxint renamed');
    expect(screen.getByTestId('steering-queued').textContent).toContain('after you decide above');
    view.rerender(
      <Theme>
        <ChatResponse question="q" answer="" messageId="m1" runId={RUN} isLastMessage isStreaming streamingParts={[...parts, { type: 'user_input', content: 'Call it uxint renamed', messageSeq: 41, runId: RUN }]} />
      </Theme>,
    );
    expect(screen.queryByTestId('steering-queued')).toBeNull();
    expect(screen.getByTestId('steering-message')).toBeTruthy();
  });

  it('UXW-4b: every answer of a run that took messages reads in order, none of it folded away', () => {
    slot();
    renderAnswer({
      answer: '103',
      persistedParts: [
        tool('c1', 'Search'),
        { type: 'text', content: 'The essay.\n\n---\nConfidence: High', runId: RUN },
        { type: 'user_input', content: '2 plus 100?', messageSeq: 1, runId: RUN },
        { type: 'text', content: '102', runId: RUN },
        { type: 'user_input', content: '3 plus 100?', messageSeq: 2, runId: RUN },
        { type: 'text', content: '103', isFinal: true, runId: RUN },
      ],
    });
    const earlier = screen.getByTestId('earlier-replies');
    expect(earlier.closest('[inert]')).toBeNull();
    const text = document.body.textContent ?? '';
    const at = ['The essay.', '2 plus 100?', '102', '3 plus 100?', '103'].map((words) => text.indexOf(words));
    expect(at).toEqual([...at].sort((a, b) => a - b));
    expect(at[0]).toBeGreaterThan(-1);
    expect(text.split('The essay.')).toHaveLength(2);
    expect(text).not.toContain('Confidence: High');
  });

  it('UXW-4d: finished answers stay when the answer to the last message fails', () => {
    slot();
    renderAnswer({
      answer: 'The model did not answer.',
      failed: true,
      persistedParts: [
        { type: 'text', content: 'The essay.', runId: RUN },
        { type: 'user_input', content: '2 plus 100?', messageSeq: 1, runId: RUN },
      ],
    });
    const earlier = screen.getByTestId('earlier-replies');
    expect(earlier.textContent).toContain('The essay.');
    expect(earlier.textContent).toContain('2 plus 100?');
    const text = document.body.textContent ?? '';
    expect(text.indexOf('The model did not answer.')).toBeGreaterThan(text.indexOf('2 plus 100?'));
  });

  describe('UXW-4c: an earlier answer shows its citations as the last one does', () => {
    const source = (n: number, name = `Doc ${n}`) => ({
      content: name,
      chunkIndex: n,
      citationType: 'vectordb|document',
      metadata: { recordId: `r${n}`, recordName: name, connector: 'DRIVE', recordType: 'FILE', webUrl: `https://drive.test/${n}` },
    }) as unknown as NonNullable<MessagePart['citations']>[number];
    const asked: MessagePart = { type: 'user_input', content: 'and B?', messageSeq: 1, runId: RUN };
    const chips = (within: Element) => [...within.querySelectorAll('.citation-pill')].map((chip) => chip.getAttribute('aria-label'));

    it('saved: with the numbers and sources of the message', () => {
      slot();
      renderAnswer({
        answer: 'B is two [2](/record/r2/preview#blockIndex=0).',
        citationMaps: buildCitationMapsFromStreaming([source(1), source(2)]),
        persistedParts: [
          { type: 'text', content: 'A is one [1](/record/r1/preview#blockIndex=0), or [x](https://a.test/x).', runId: RUN },
          asked,
          { type: 'text', content: 'B is two [2](/record/r2/preview#blockIndex=0).', isFinal: true, runId: RUN },
        ],
      });
      const earlier = screen.getByTestId('earlier-replies');
      expect(chips(earlier)).toEqual(['Citation 1: Doc 1 1']);
      expect(earlier.querySelector('a[href^="/record/"]')).toBeNull();
      expect(chips(document.body)).toEqual(['Citation 1: Doc 1 1', 'Citation 2: Doc 2 2']);
    });

    it('a withheld one says why, above the failure', () => {
      slot();
      renderAnswer({
        answer: 'This run took too long.',
        failed: true,
        persistedParts: [
          { type: 'text', content: 'server words', answerHidden: { redacted: true, reason: 'access_check_unavailable' }, runId: RUN },
          asked,
          { type: 'text', content: 'This run took too long.', isFinal: true, runId: RUN },
        ],
      });
      const earlier = screen.getByTestId('earlier-replies');
      expect(earlier.textContent).toContain("We couldn't check your access");
      expect(earlier.textContent).not.toContain('server words');
      expect(earlier.textContent).toContain('and B?');
      expect(document.body.textContent).toContain('This run took too long.');
    });

    it('live: with its own sources, while the next answer numbers its own from 1', () => {
      slot({ isStreaming: true });
      renderAnswer({
        isStreaming: true,
        streamingContent: 'B is two [1](/record/r2/preview#blockIndex=0) so far.',
        streamingCitationMaps: buildCitationMapsFromStreaming([source(1, 'Doc B')]),
        streamingParts: [
          { type: 'text', content: 'A is one [1](/record/r1/preview#blockIndex=0).', citations: [source(1, 'Doc A')], settled: true, runId: RUN },
          asked,
          { type: 'text', content: 'B is two [source](ref4) so far.', runId: RUN },
        ],
      });
      expect(chips(screen.getByTestId('earlier-replies'))).toEqual(['Citation 1: Doc A 1']);
    });

    it('with no sources known, no marker is left in the words, nor the next answer’s source put on them', () => {
      slot({ isStreaming: true });
      renderAnswer({
        isStreaming: true,
        streamingContent: 'B is two.',
        streamingCitationMaps: buildCitationMapsFromStreaming([source(1, 'Doc B')]),
        streamingParts: [
          { type: 'text', content: 'A is one [source](ref3), and [1](/record/r1/preview#blockIndex=0) [the plan](ref4).', settled: true, runId: RUN },
          asked,
          { type: 'text', content: 'B is two.', runId: RUN },
        ],
      });
      const earlier = screen.getByTestId('earlier-replies');
      expect(chips(earlier)).toEqual([]);
      expect(earlier.textContent).toContain('the plan');
      expect(earlier.textContent).not.toMatch(/ref\d|source|\[/);
    });
  });

  it('UXW-5: a new run on the slot drops the old run’s waiting state and queued messages', () => {
    const id = slot({ durableRun: { runId: RUN, sessionId: 's', agentId: 'a' }, interactionWaiting: { count: 1, paused: true }, queuedSteers: [{ messageSeq: 1, text: 'x' }] });
    useChatStore.getState().updateSlot(id, { durableRun: { runId: RUN2, sessionId: 's', agentId: 'a' } });
    const after = useChatStore.getState().slots[id];
    expect([after.interactionWaiting, after.queuedSteers]).toEqual([null, []]);
  });
});

