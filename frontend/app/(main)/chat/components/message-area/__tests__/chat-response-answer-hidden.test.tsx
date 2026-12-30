import React from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react';
import '@/lib/__tests__/test-i18n';
import { installBrowserShims, renderInTheme } from '@/app/(main)/agents/agent-builder/__tests__/agent-builder-harness';
import { useChatStore } from '@/chat/store';
import { buildMessagePairs } from '../message-pairs';
import { loadHistoricalMessages } from '../../../runtime';

vi.mock('next/navigation', () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock('@/app/components/ui/MaterialIcon', () => ({ MaterialIcon: () => null }));
vi.mock('@/lib/hooks/use-is-mobile', () => ({ useIsMobile: () => false }));
vi.mock('@/app/(main)/workspace/mcp-servers/api', () => ({ McpServersApi: {} }));
const { streamMessageForSlot, buildRequest } = vi.hoisted(() => ({
  streamMessageForSlot: vi.fn(),
  buildRequest: vi.fn(() => ({ query: 'q' })),
}));
vi.mock('../../../streaming', () => ({ streamMessageForSlot }));
vi.mock('../../../runtime', async (importOriginal) => ({ ...(await importOriginal<object>()), buildStreamChatRequestForSlot: buildRequest }));
vi.mock('../render-slot', async (importOriginal) => ({ ...(await importOriginal<object>()), useRenderSlotId: () => 'slot-1' }));

const hub = vi.hoisted(() => ({ getNodeChildren: vi.fn() }));
vi.mock('@/app/(main)/knowledge-base/api', async (importOriginal) => ({ ...(await importOriginal<object>()), KnowledgeHubApi: hub }));

import { ErrorType } from '@/lib/api/api-error';
import { useToastStore } from '@/lib/store/toast-store';
import { ChatResponse } from '../chat-response';
import { answerOffers } from './answer-actions';

const renderRow = (props: Partial<React.ComponentProps<typeof ChatResponse>> = {}) =>
  renderInTheme(
    <ChatResponse
      question="What was Q3 revenue?"
      answer="This answer is hidden because it used a source you don't have access to, for example a connector or file whose sharing was changed. Ask your admin if you need it."
      messageId="msg-1"
      isLastMessage
      {...props}
    />,
  );

beforeEach(() => {
  installBrowserShims();
  hub.getNodeChildren.mockReset().mockResolvedValue({ breadcrumbs: [] });
  useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false } } as never });
});
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useChatStore.setState({ activeSlotId: null, slots: {} });
});

describe('ChatResponse answer removed because a file it used was deleted', () => {
  const REMOVED = 'This answer was removed because a file it used was deleted.';
  const KEPT = 'The board meets Monday.';

  it('stands one line and Ask again in place of the answer: no text, tabs, sources, citations or action row', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, convId: 'conv-1' } } as never });
    renderRow({ answer: '', sourceRemoved: true });
    expect(screen.getAllByTestId('source-removed-notice')).toHaveLength(1);
    expect(screen.getByTestId('source-removed-notice').textContent).toBe(`${REMOVED}Ask again`);
    expect(screen.queryByRole('tablist')).toBeNull();
    expect(screen.queryByRole('tabpanel')).toBeNull();
    // The answer's own action row (rate, copy, regenerate, read aloud), and its ⋯ with them, is gone.
    expect(answerOffers('Like')).toBe(false);
    expect(answerOffers('Regenerate')).toBe(false);
    expect(screen.queryByRole('button', { name: 'More options' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Ask again' }).className).toContain('touch-size');
  });

  it('shows none of the saved text even if some came back with the flag', () => {
    renderRow({ answer: KEPT, sourceRemoved: true });
    expect(document.body.textContent).not.toContain(KEPT);
    expect(screen.getByTestId('source-removed-notice').textContent).toContain(REMOVED);
  });

  it('Ask again sends the same question again', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, convId: 'conv-1' } } as never });
    renderRow({ answer: '', sourceRemoved: true });
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    expect(buildRequest).toHaveBeenCalledWith('slot-1', 'What was Q3 revenue?');
  });

  it('Ask again is off while an answer is being written in the chat', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: true, convId: 'conv-1' } } as never });
    renderRow({ answer: '', sourceRemoved: true });
    expect((screen.getByRole('button', { name: 'Ask again' }) as HTMLButtonElement).disabled).toBe(true);
  });

  it('someone the chat was shared with sees only the line, without Ask again', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, isOwner: false, convId: 'conv-1' } } as never });
    renderRow({ answer: '', sourceRemoved: true });
    expect(screen.getByTestId('source-removed-notice').textContent).toBe(REMOVED);
    expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
  });

  it('a Compare column shows the line without Ask again', () => {
    renderRow({ answer: '', sourceRemoved: true, columnMode: true });
    expect(screen.getByTestId('source-removed-notice').textContent).toBe(REMOVED);
    expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
  });

  it('removed wins over hidden: one line, never the access notice', () => {
    renderRow({ answer: '', answerHidden: { redacted: true, reason: 'no_longer_accessible' }, sourceRemoved: true });
    expect(screen.getAllByTestId('source-removed-notice')).toHaveLength(1);
    expect(screen.queryByTestId('answer-hidden')).toBeNull();
    expect(screen.getAllByRole('button', { name: 'Ask again' })).toHaveLength(1);
    expect(document.body.textContent).not.toMatch(/access|sharing|shared/i);
  });

  it('an older object value is not a removal: the answer and its actions show as saved', () => {
    renderRow({ answer: KEPT, sourceRemoved: { scope: 'part' } as never });
    expect(screen.queryByTestId('source-removed-notice')).toBeNull();
    expect(document.body.textContent).toContain(KEPT);
    expect(answerOffers('Like')).toBe(true);
  });

  it('a saved removed reply loads into a row that renders the line', () => {
    const base = {
      contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], feedback: [],
      createdAt: '2026-12-11T00:00:00.000Z', updatedAt: '2026-12-11T00:00:00.000Z',
    };
    const loaded = loadHistoricalMessages([
      { ...base, _id: 'u1', messageType: 'user_query', content: 'What was Q3 revenue?' },
      { ...base, _id: 'b1', messageType: 'bot_response', content: '', sourceRemoved: true },
    ] as never);
    const [pair] = buildMessagePairs(loaded.messages as never, {
      isStreaming: false, streamingQuestion: '', pendingCollections: [], regenerateMessageId: null, emptyCitationMaps: {} as never,
    });
    expect(pair.sourceRemoved).toBe(true);
    renderRow({ answer: pair.answer, sourceRemoved: pair.sourceRemoved });
    expect(screen.getByTestId('source-removed-notice').textContent).toContain(REMOVED);
  });
});

describe('ChatResponse hidden answer', () => {
  it('shows the question and the lost-access notice instead of the answer actions', () => {
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' } });

    expect(screen.getByText('What was Q3 revenue?')).toBeTruthy();
    expect(screen.getByTestId('answer-hidden').textContent).toContain('This answer is hidden because it used a source you no longer have access to');
    expect(screen.getByTestId('answer-hidden').textContent).toContain('or ask again to get an answer from what you can open now.');
    expect(answerOffers('Regenerate')).toBe(false);
  });

  it('someone the chat was shared with is told to ask their admin, and is not pointed at Ask again', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, isOwner: false, convId: 'conv-1' } } as never });
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' } });
    const notice = screen.getByTestId('answer-hidden').textContent ?? '';
    expect(notice).toContain("This answer is hidden because it used a source you don't have access to");
    expect(notice).toContain('Ask your admin if you need it.');
    expect(notice).not.toContain('ask again');
  });

  it('says a source was deleted, not that access was lost, on the reader\'s own answer, and offers to ask again', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, isOwner: true, convId: 'conv-1' } } as never });
    renderRow({ answerHidden: { redacted: true, reason: 'deleted' } });
    const notice = screen.getByTestId('answer-hidden').textContent ?? '';
    expect(notice).toContain('the assistant read a source for it that was deleted since. Ask again to get an answer');
    expect(notice).not.toContain('access');
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    expect(buildRequest).toHaveBeenCalledWith('slot-1', 'What was Q3 revenue?');
  });

  it.each([
    ['to a reader the chat was shared with', { isOwner: false }, false],
    ['inside a Compare column', { isOwner: true }, true],
  ])('names the deletion without pointing at Ask again %s', (_where, slot, columnMode) => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, convId: 'conv-1', ...slot } } as never });
    renderRow({ answerHidden: { redacted: true, reason: 'deleted' }, columnMode });
    expect(screen.getByTestId('answer-hidden').textContent).toBe('This answer is hidden because a source it used was deleted.');
    expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
  });

  it('says access could not be confirmed when the check was unavailable', () => {
    renderRow({ answerHidden: { redacted: true, reason: 'access_check_unavailable' } });
    expect(screen.getByTestId('answer-hidden').textContent).toContain("We couldn't check your access to the sources this answer used, so it's hidden for now. Try again in a moment.");
  });

  it('a check that could not run offers Try again, which reads the chat again, and never Ask again', () => {
    const original = useChatStore.getState().invalidateConversation;
    const invalidateConversation = vi.fn();
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, convId: 'conv-1' } } as never, invalidateConversation });
    try {
      renderRow({ answerHidden: { redacted: true, reason: 'access_check_unavailable' } });

      expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
      expect(invalidateConversation).toHaveBeenCalledWith('conv-1');
      expect(streamMessageForSlot).not.toHaveBeenCalled();
    } finally {
      useChatStore.setState({ invalidateConversation: original });
    }
  });

  it('Try again is offered to someone the chat was shared with too: it only reads', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, isOwner: false, convId: 'conv-1' } } as never });
    renderRow({ answerHidden: { redacted: true, reason: 'access_check_unavailable' } });
    expect(screen.getByRole('button', { name: 'Try again' })).toBeTruthy();
  });

  it('Ask again sends the same question as a new turn of this chat', () => {
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' } });
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));

    expect(buildRequest).toHaveBeenCalledWith('slot-1', 'What was Q3 revenue?');
    expect(streamMessageForSlot).toHaveBeenCalledWith('slot-1', 'What was Q3 revenue?', { query: 'q', filters: { apps: [], kb: [] } });
  });

  it('Ask again is off while an answer is being written in the chat, and on again after it', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: true, convId: 'conv-1' } } as never });
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' } });
    const button = screen.getByRole('button', { name: 'Ask again' }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    fireEvent.click(button);
    expect(streamMessageForSlot).not.toHaveBeenCalled();
    act(() => useChatStore.setState({ slots: { 'slot-1': { isStreaming: false, convId: 'conv-1' } } as never }));
    expect(button.disabled).toBe(false);
  });

  it.each([
    ['a hidden answer', { answerHidden: { redacted: true, reason: 'deleted' } }],
    ['a removed one', { answer: '', sourceRemoved: true }],
  ] as const)('Ask again under %s is off while a run from another tab writes in the chat, and on again after it', (_label, props) => {
    const slot = { isStreaming: false, isOwner: true, convId: 'conv-1' };
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { ...slot, remoteRunInProgress: true } } as never });
    renderRow(props as never);
    const button = screen.getByRole('button', { name: 'Ask again' }) as HTMLButtonElement;
    expect(button.disabled).toBe(true);
    act(() => useChatStore.setState({ slots: { 'slot-1': { ...slot, remoteRunInProgress: false } } as never }));
    expect(button.disabled).toBe(false);
    fireEvent.click(button);
    expect(streamMessageForSlot).toHaveBeenCalledTimes(1);
  });

  it('Ask again resends the hidden turn\'s own filters and files, not the composer\'s', async () => {
    const node = (id: string) => ({ id, name: id, nodeType: '', connector: '' });
    const att = { recordId: 'r1', recordName: 'a.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v1' };
    const request: Record<string, unknown> = { query: 'q', filters: { apps: ['composer'], kb: [] } };
    buildRequest.mockReturnValueOnce(request as never);
    renderRow({
      answerHidden: { redacted: true, reason: 'no_longer_accessible' },
      appliedFilters: { apps: [node('app-1')], kb: [node('kb-1')], records: [node('rec-1')] },
      attachments: [att],
    });
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));

    await waitFor(() => expect(streamMessageForSlot).toHaveBeenCalled());
    expect(request.filters).toEqual({ apps: ['app-1'], kb: ['kb-1'], records: ['rec-1'] });
    expect(request.attachments).toEqual([att]);
  });

  it('Ask again sends no source that is shown without its id, in the filters or in what is stored of them', async () => {
    const request: Record<string, unknown> = { query: 'q', filters: { apps: [], kb: [] } };
    buildRequest.mockReturnValueOnce(request as never);
    const node = { id: 'app-1', name: 'Jira', nodeType: 'app', connector: 'Jira' };
    const closed = { redacted: true, name: 'Restricted source' };
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, appliedFilters: { apps: [closed, node], kb: [closed] } as never });
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    await waitFor(() => expect(streamMessageForSlot).toHaveBeenCalledTimes(1));
    const [, , sent] = streamMessageForSlot.mock.calls[0]!;
    expect(sent.appliedFilters).toEqual({ apps: [node], kb: [] });
    expect(sent.filters).toMatchObject({ apps: ['app-1'], kb: [] });
  });

  it('Ask again sends nothing, instead of asking everything, when every source is shown without its id', async () => {
    useToastStore.setState({ toasts: [] });
    useChatStore.getState().setFilters({ apps: [], kb: [] });
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, appliedFilters: { apps: [{ redacted: true, name: 'Restricted source' }], kb: [] } as never });
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    await waitFor(() => expect(useToastStore.getState().toasts).toHaveLength(1));
    expect(streamMessageForSlot).not.toHaveBeenCalled();
  });

  it("Ask again in a project's chat asks in no source when every source is shown without its id", async () => {
    useChatStore.setState({ slots: { 'slot-1': { isStreaming: false, convId: 'conv-1', projectId: 'p-1' } } as never });
    buildRequest.mockReturnValueOnce({ query: 'q', filters: { apps: [], kb: [] } } as never);
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, appliedFilters: { apps: [{ redacted: true, name: 'Restricted source' }], kb: [] } as never });
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    await waitFor(() => expect(streamMessageForSlot).toHaveBeenCalledTimes(1));
    const [, , sent] = streamMessageForSlot.mock.calls[0]!;
    expect(sent).toMatchObject({ filters: { apps: [], kb: [] }, noSources: true, appliedFilters: { apps: [], kb: [], narrowed: true } });
  });

  describe("when the person can't open a source the question was asked in any more", () => {
    const node = (id: string) => ({ id, name: id, nodeType: 'app', connector: 'KB' });
    const askAgainIn = (apps: string[]) => {
      renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, appliedFilters: { apps: apps.map(node), kb: [] } });
      fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
    };
    const askAgainButton = () => screen.getByRole('button', { name: 'Ask again' }) as HTMLButtonElement;

    beforeEach(() => {
      useToastStore.setState({ toasts: [] });
      useChatStore.setState({ collectionMetaCache: {} });
      useChatStore.getState().setFilters({ apps: [], kb: [] });
      hub.getNodeChildren.mockImplementation(async (_type: string, id: string) => {
        if (id === 'lost') throw { type: ErrorType.NOT_FOUND, message: 'Node not found', statusCode: 404 };
        return { breadcrumbs: [] };
      });
    });

    it('Ask again sends the question without it', async () => {
      const request: Record<string, unknown> = { query: 'q' };
      buildRequest.mockReturnValueOnce(request as never);
      askAgainIn(['lost', 'open']);

      expect(askAgainButton().disabled).toBe(true);
      await waitFor(() => expect(streamMessageForSlot).toHaveBeenCalledTimes(1));
      expect(request).toMatchObject({ filters: { apps: ['open'] }, appliedFilters: { apps: [node('open')] } });
    });

    it('Ask again sends nothing and says so when no other is left', async () => {
      askAgainIn(['lost']);

      await waitFor(() => expect(useToastStore.getState().toasts).toHaveLength(1));
      expect(streamMessageForSlot).not.toHaveBeenCalled();
      expect(askAgainButton().disabled).toBe(false);
    });

    it.each([
      ['another chat', () => useChatStore.setState({ activeSlotId: 'slot-2' })],
      ["an agent's chat", () => window.history.replaceState(null, '', '/chat/?agentId=agent-9')],
      ['another answer', () => useChatStore.setState({ slots: { 'slot-1': { isStreaming: true } } as never })],
      ['a run from another tab', () => useChatStore.setState({ slots: { 'slot-1': { isStreaming: false, remoteRunInProgress: true } } as never })],
    ])('Ask again is not sent, and says so, once %s came first', async (_label, change) => {
      try {
        askAgainIn(['open']);
        act(change);
        await waitFor(() => expect(useToastStore.getState().toasts).toHaveLength(1));
        expect(useToastStore.getState().toasts[0].title).toContain("wasn't sent");
        expect(streamMessageForSlot).not.toHaveBeenCalled();
      } finally {
        window.history.replaceState(null, '', '/');
      }
    });

    it('Ask again then goes in what the person chose instead', async () => {
      useChatStore.getState().setFilters({ apps: ['chosen'], kb: [] });
      const request: Record<string, unknown> = { query: 'q' };
      buildRequest.mockReturnValueOnce(request as never);
      askAgainIn(['lost']);

      await waitFor(() => expect(streamMessageForSlot).toHaveBeenCalledTimes(1));
      expect(request.filters).toMatchObject({ apps: ['chosen'] });
    });
  });

  it('Ask again resets to no filters when the original turn had none', () => {
    const request: Record<string, unknown> = { query: 'q', filters: { apps: ['composer'], kb: ['picked'] }, appliedFilters: { apps: [], kb: [] } };
    buildRequest.mockReturnValueOnce(request as never);
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' } });
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));

    expect(request.filters).toEqual({ apps: [], kb: [] });
    expect(request).not.toHaveProperty('appliedFilters');
  });

  it("Ask again in an agent chat sends an unscoped question on the agent's own sources, not on none", () => {
    useChatStore.setState({ agentKnowledgeDefaults: { apps: ['jira-1'], kb: ['kb-1', 'kb-2'] } });
    const request: Record<string, unknown> = { query: 'q', agentId: 'agent-1', filters: { apps: ['composer'], kb: [] }, appliedFilters: { apps: [], kb: [] } };
    buildRequest.mockReturnValueOnce(request as never);
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' } });
    fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));

    expect(request.filters).toEqual({ apps: ['jira-1'], kb: ['kb-1', 'kb-2'] });
    expect(request).not.toHaveProperty('appliedFilters');
    useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] } });
  });

  it("Ask again in an agent chat sends a list the question left out as the agent's own sources of that kind", () => {
    useChatStore.setState({ slots: { 'slot-1': { isStreaming: false, threadAgentId: 'agent-1' } } as never, agentKnowledgeDefaults: { apps: ['jira-1'], kb: ['kb-1', 'kb-2'] } });
    try {
      const request: Record<string, unknown> = { query: 'q', agentId: 'agent-1', filters: { apps: ['composer'], kb: [] } };
      buildRequest.mockReturnValueOnce(request as never);
      renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, appliedFilters: { kb: [{ id: 'kb-2' }] } as never });
      fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));

      expect(request.filters).toEqual({ apps: ['jira-1'], kb: ['kb-2'] });
    } finally {
      useChatStore.setState({ agentKnowledgeDefaults: { apps: [], kb: [] } });
    }
  });

  describe('where the list sends its questions itself (a group chat)', () => {
    const node = (id: string) => ({ id, name: id, nodeType: '', connector: '' });
    const att = { recordId: 'r1', recordName: 'a.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v1' };

    it('Ask again hands it the turn with its own scope and files, and sends nothing itself', async () => {
      const onAskAgain = vi.fn();
      const appliedFilters = { apps: [node('app-1')], kb: [] };
      renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, onAskAgain, appliedFilters, attachments: [att] });
      fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));

      await waitFor(() => expect(onAskAgain).toHaveBeenCalled());
      expect(onAskAgain).toHaveBeenCalledExactlyOnceWith({ question: 'What was Q3 revenue?', attachments: [att], collections: undefined, appliedFilters, exactScope: true });
      expect(streamMessageForSlot).not.toHaveBeenCalled();
    });

    it('it decides itself about a run it did not start', () => {
      const onAskAgain = vi.fn();
      useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, remoteRunInProgress: true, convId: 'conv-1' } } as never });
      renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, onAskAgain });
      fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));
      expect(onAskAgain).toHaveBeenCalledTimes(1);
    });

    it('Ask again waits for the answer being written, as elsewhere', () => {
      const onAskAgain = vi.fn();
      useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: true } } as never });
      renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, onAskAgain });
      fireEvent.click(screen.getByRole('button', { name: 'Ask again' }));

      expect(onAskAgain).not.toHaveBeenCalled();
      expect(streamMessageForSlot).not.toHaveBeenCalled();
    });

    it('is offered to the same people: not to someone the chat was shared with, nor for a check that could not run', () => {
      const onAskAgain = vi.fn();
      renderRow({ answerHidden: { redacted: true, reason: 'access_check_unavailable' }, onAskAgain });
      expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
      cleanup();
      useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, isOwner: false } } as never });
      renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, onAskAgain });
      expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
    });
  });

  it('carries the marker of a hidden failure row (type error) to its row', () => {
    const rows = loadHistoricalMessages([
      { _id: 'u', messageType: 'user_query', content: 'Q', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], referenceData: [], modelInfo: {}, createdAt: '', updatedAt: '', feedback: [] },
      { _id: 'e', messageType: 'error', content: 'hidden', contentFormat: 'MARKDOWN', citations: [], followUpQuestions: [], referenceData: [], modelInfo: {}, createdAt: '', updatedAt: '', feedback: [], answerHidden: { redacted: true, reason: 'no_longer_accessible' } },
    ] as never);
    const custom = rows.messages.find((m) => m.id === 'e')?.metadata?.custom as { answerHidden?: unknown };
    expect(custom.answerHidden).toEqual({ redacted: true, reason: 'no_longer_accessible' });
    // Someone else's failed run reads as any other hidden answer: nothing on the row says it failed.
    expect(custom).not.toHaveProperty('failed');
    expect(custom).not.toHaveProperty('streamError');
  });

  it('draws a hidden answer as its notice, never as a failed reply, whatever code comes with it', () => {
    renderRow({
      answerHidden: { redacted: true, reason: 'no_longer_accessible' },
      streamError: { code: 'answer_failed' },
      failed: true,
    });

    expect(screen.getByTestId('answer-hidden')).toBeTruthy();
    expect(screen.queryByTestId('answer-failed')).toBeNull();
  });

  it('shows the notice without Ask again to someone the chat was shared with', () => {
    useChatStore.setState({ activeSlotId: 'slot-1', slots: { 'slot-1': { isStreaming: false, isOwner: false } } as never });
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' } });

    expect(screen.getByTestId('answer-hidden').textContent).toContain("used a source you don't have access to");
    expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
  });

  it('shows the notice without Ask again inside a Compare column, and does not tell its owner to ask again there', () => {
    renderRow({ answerHidden: { redacted: true, reason: 'no_longer_accessible' }, columnMode: true });

    const notice = screen.getByTestId('answer-hidden').textContent ?? '';
    expect(notice).toContain('Ask your admin if you need it.');
    expect(notice).not.toContain('ask again');
    expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
  });

  it.each([
    ['personal', "it was made with the access of the person who asked, which you don't have. Ask the question yourself to get an answer from what you can open."],
    ['agent', 'it used an agent you can\'t use'],
    ['deleted', 'a source it used was deleted'],
    ['stopped', 'The person who asked stopped this answer.'],
    ['no_access', "it used a source you don't have access to"],
    ['sources_not_known', "Not everyone in this chat can see this answer, because its sources aren't known. Ask the question yourself to get an answer from what you can open."],
  ] as const)('someone else\'s answer hidden as %s says that cause, and offers no Ask again', (reason, words) => {
    renderRow({ answerHidden: { redacted: true, reason } });
    expect(screen.getByTestId('answer-hidden').textContent).toContain(words);
    expect(screen.queryByRole('button', { name: 'Ask again' })).toBeNull();
  });

  it('shows no notice for an ordinary answer', () => {
    renderRow({ answer: 'Revenue was 4M.' });
    expect(screen.queryByTestId('answer-hidden')).toBeNull();
  });
});

describe('buildMessagePairs hidden answer', () => {
  it('carries the marker from the stored message to its row', () => {
    const marker = { redacted: true, reason: 'no_longer_accessible' } as const;
    const pairs = buildMessagePairs(
      [
        { id: 'u', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a', role: 'assistant', content: [{ type: 'text', text: 'x' }], metadata: { custom: { messageId: 'a', answerHidden: marker } } },
      ],
      { isStreaming: false, streamingQuestion: '', pendingCollections: [], regenerateMessageId: null, emptyCitationMaps: {} as never },
    );
    expect(pairs[0].answerHidden).toEqual(marker);
  });
});
