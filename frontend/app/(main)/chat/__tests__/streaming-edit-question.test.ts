/**
 * Editing the last question: `streamRegenerateForSlot` with an edited query
 * sends it to the regenerate endpoint, shows it at once, keeps it once the
 * saved thread loads, and puts the stored question back if the run fails.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import type { ThreadMessageLike } from '@assistant-ui/react';
import {
  installMemoryStorage,
  jsonResponse,
  jwtExpiringIn,
  sseFrame,
  sseResponse,
} from '@/lib/api/__tests__/sse-response';
import { NOT_ALLOWED, NOT_ALLOWED_TEXT, withTestAdminRefusals } from '@/lib/api/__tests__/admin-refusals-double';
import deDE from '@/lib/i18n/locales/de-DE.json';
import type { ConversationMessage } from '../types';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  const rules = await vi.importActual<typeof import('@/app/(main)/chat/approval-ask-rules')>('@/app/(main)/chat/approval-ask-rules');
  const runErrors = await vi.importActual<typeof import('@/app/(main)/chat/run-error-extras')>('@/app/(main)/chat/run-error-extras');
  const { defaultChatExtension } = await vi.importActual<typeof import('@/app/(main)/chat/chat-extension')>(
    '@/app/(main)/chat/chat-extension',
  );
  return {
    useAuthStore: auth.useAuthStore,
    approvalAskRules: rules.approvalAskRules,
    runErrorExtras: runErrors.runErrorExtras,
    logoutAndRedirect: vi.fn(),
    chatExtension: defaultChatExtension,
  };
});

const { useAuthStore } = await import('@/config');
const { useChatStore } = await import('../store');
const { streamRegenerateForSlot, withEditedQuestion, withoutQuestionCard, editWasNotTaken } = await import('../streaming');
const { ChatStreamError } = await import('../stream-error');
const { StreamError, sessionExpiredError } = await import('@/lib/api/stream-errors');
const { getThreadMessagePlainText } = await import('../runtime');
const { apiClient } = await import('@/lib/api');
const { ChatApi } = await import('../api');
const { toast } = await import('@/lib/store/toast-store');
const { i18n } = await import('@/lib/i18n');
const { KnowledgeHubApi } = await import('@/app/(main)/knowledge-base/api');

const fetchMock = vi.fn<typeof fetch>();
const initialState = useChatStore.getState();
const MODEL = { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' };

function frame(type: string, fields: Record<string, unknown> = {}): string {
  return sseFrame(type, { type, ...fields });
}

function stored(overrides: Partial<ConversationMessage>): ConversationMessage {
  return {
    _id: 'm',
    messageType: 'user_query',
    content: '',
    contentFormat: 'MARKDOWN',
    citations: [],
    followUpQuestions: [],
    feedback: [],
    createdAt: '2026-09-18T00:00:00.000Z',
    updatedAt: '2026-09-18T00:00:00.000Z',
    ...overrides,
  } as ConversationMessage;
}

function conversationWith(question: string, answer: string, { status = 'complete', updatedAt = '2026-09-18T00:00:00.000Z' } = {}) {
  return {
    _id: 'conv-1',
    id: 'conv-1',
    title: 'Revenue',
    createdAt: '2026-09-18T00:00:00.000Z',
    updatedAt: '2026-09-18T00:00:00.000Z',
    isShared: false,
    status,
    modelInfo: { modelKey: 'm1', modelName: 'gpt-5' },
    messages: [
      stored({ _id: 'q1', messageType: 'user_query', content: question }),
      stored({ _id: 'a1', messageType: 'bot_response', content: answer, updatedAt }),
    ],
  };
}

function threadWith(question: string): ThreadMessageLike[] {
  return [
    { id: 'q1', role: 'user', content: [{ type: 'text', text: question }] },
    { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
  ];
}

function newSlot(question = 'Old question'): string {
  const slotId = useChatStore.getState().createSlot('conv-1');
  useChatStore.setState({ activeSlotId: slotId });
  useChatStore.getState().updateSlot(slotId, {
    messages: threadWith(question),
    rawMessages: conversationWith(question, 'old answer').messages,
  });
  return slotId;
}

/** What the server has once its run went on after the connection dropped: going still, or over with the answer anew. */
const stillRunning = () => ({ data: { conversation: conversationWith('Old question', 'old answer', { status: 'Inprogress' }) } });
const answeredAnew = (question: string) => ({
  data: { conversation: conversationWith(question, 'new answer', { updatedAt: '2026-09-18T00:05:00.000Z' }) },
});

const slot = (id: string) => useChatStore.getState().slots[id];
const questionOf = (id: string) => getThreadMessagePlainText(slot(id).messages[0]);
const sentBody = () => JSON.parse(String(fetchMock.mock.calls[0][1]?.body));

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600) });
  useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
  window.history.replaceState(null, '', '/chat/');
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('withEditedQuestion', () => {
  it('swaps the text of the question that sits before the answer', () => {
    const out = withEditedQuestion(threadWith('Old'), 'a1', 'New');

    expect(out.map((m) => getThreadMessagePlainText(m))).toEqual(['New', 'old answer']);
  });

  it('finds the answer by its stored message id as well as its row id', () => {
    const thread = threadWith('Old');
    thread[1] = { ...thread[1], id: 'row-9', metadata: { custom: { messageId: 'a1' } } };

    expect(getThreadMessagePlainText(withEditedQuestion(thread, 'a1', 'New')[0])).toBe('New');
  });

  it('leaves the thread untouched when the answer is unknown or has no question before it', () => {
    const thread = threadWith('Old');
    const lone: ThreadMessageLike[] = [thread[1]];

    expect(withEditedQuestion(thread, 'nope', 'New')).toBe(thread);
    expect(withEditedQuestion(lone, 'a1', 'New')).toBe(lone);
  });

  it('only changes the question of the answer it was given', () => {
    const thread: ThreadMessageLike[] = [
      { id: 'q0', role: 'user', content: [{ type: 'text', text: 'First' }] },
      { id: 'a0', role: 'assistant', content: [{ type: 'text', text: 'one' }] },
      ...threadWith('Old'),
    ];

    const out = withEditedQuestion(thread, 'a1', 'New');

    expect(out.map((m) => getThreadMessagePlainText(m))).toEqual(['First', 'one', 'New', 'old answer']);
  });
});

describe('regenerating with an edited question', () => {
  it('sends the new question to the regenerate endpoint and shows it before the answer arrives', async () => {
    const slotId = newSlot();
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    fetchMock.mockImplementationOnce(async () => {
      await gate;
      return sseResponse([
        frame('TEXT_MESSAGE_START'),
        frame('TEXT_MESSAGE_CONTENT', { delta: 'new' }),
        frame('RUN_FINISHED', { result: {} }),
      ]);
    });
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: conversationWith('Edited question', 'new answer') },
    });

    const run = streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    expect(questionOf(slotId)).toBe('Edited question');
    expect(slot(slotId).isStreaming).toBe(true);
    release();
    await run;

    expect(String(fetchMock.mock.calls[0][0])).toContain('/api/v1/conversations/conv-1/message/a1/regenerate');
    expect(sentBody().query).toBe('Edited question');
    expect(slot(slotId).isStreaming).toBe(false);
    expect(slot(slotId).messages.map((m) => getThreadMessagePlainText(m))).toEqual(['Edited question', 'new answer']);
  });

  it('sends no question when the user did not edit it', async () => {
    const slotId = newSlot();
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_FINISHED', { result: {} })]));
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: conversationWith('Old question', 'new answer') },
    });

    await streamRegenerateForSlot(slotId, 'a1', MODEL);

    expect(sentBody()).not.toHaveProperty('query');
    expect(questionOf(slotId)).toBe('Old question');
  });

  it('in a project, keeps every source off, but not for a question that says nobody narrowed them', async () => {
    for (const [narrowed, off] of [[undefined, true], [true, true], [false, undefined]] as const) {
      fetchMock.mockReset();
      const slotId = newSlot();
      const [asked, answer] = slot(slotId).messages;
      const applied = { apps: [], kb: [], ...(narrowed !== undefined && { narrowed }) };
      useChatStore.getState().updateSlot(slotId, {
        projectId: 'p-1',
        messages: [{ ...asked, metadata: { custom: { appliedFilters: applied } } }, answer],
      });
      fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_FINISHED', { result: {} })]));
      vi.spyOn(apiClient, 'get').mockResolvedValueOnce({ data: { conversation: conversationWith('Old question', 'new answer') } });

      await streamRegenerateForSlot(slotId, 'a1', MODEL, { apps: [], kb: [] });

      expect(sentBody().noSources, String(narrowed)).toBe(off);
    }
  });

  it('puts the stored question back when the request fails', async () => {
    const slotId = newSlot();
    fetchMock.mockResolvedValueOnce(jsonResponse(500, {}));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    expect(sentBody().query).toBe('Edited question');
    expect(slot(slotId).isStreaming).toBe(false);
    expect(questionOf(slotId)).toBe('Old question');
    expect(getThreadMessagePlainText(slot(slotId).messages[1])).toBe('old answer');
  });

  it('says the edit was not saved when the request is refused (an answer asked on the wrong route got a 404)', async () => {
    const { useToastStore } = await import('@/lib/store/toast-store');
    useToastStore.getState().clearAll();
    const slotId = newSlot();
    fetchMock.mockResolvedValueOnce(jsonResponse(404, { error: { code: 'CONVERSATION_NOT_FOUND' } }));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    const errors = useToastStore.getState().toasts.filter((t) => t.variant === 'error');
    expect(errors.map((t) => t.title)).toEqual(["Your edit wasn't saved. Try again."]);
    expect(questionOf(slotId)).toBe('Old question');
  });

  describe("in the reader's language, the toast is picked by the error's kind, not its words", () => {
    async function editToasts(...responses: Response[]): Promise<string[]> {
      const { useToastStore } = await import('@/lib/store/toast-store');
      useToastStore.getState().clearAll();
      const slotId = newSlot();
      for (const response of responses) fetchMock.mockResolvedValueOnce(response);
      await i18n.changeLanguage('de-DE');
      try {
        await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });
      } finally {
        await i18n.changeLanguage('en-US');
      }
      return useToastStore.getState().toasts.filter((t) => t.variant === 'error').map((t) => t.title);
    }

    it('a refusal with no readable words says the edit was not saved', async () => {
      expect(await editToasts(jsonResponse(404, { error: { code: 'CONVERSATION_NOT_FOUND' } }))).toEqual([
        deDE.chat.editNotSaved,
      ]);
    });

    it('a 403 with no words gives the no-access line, not "edit not saved"', async () => {
      expect(await editToasts(jsonResponse(403, {}))).toEqual([deDE.apiError.stream.forbidden]);
    });

    // The resumed run's stream builds its errors from the generic table; its "trouble" line says no more than the
    // chat one, so an edit refused there is also reported as not saved.
    it('a durable run whose resumed stream is refused with no words says the edit was not saved', async () => {
      // A durable frame carries its journal id (`id:`); today's loop writes none.
      const opened = sseResponse([
        `id: 1-1\n${frame('CUSTOM', { name: 'conversation_created', value: { conversationId: 'conv-1', runId: 'run-1' } })}`,
      ]);
      expect(await editToasts(opened, jsonResponse(400, {}))).toEqual([deDE.chat.editNotSaved]);
      expect(String(fetchMock.mock.calls[1][0])).toContain('/runs/run-1/stream');
    });
  });

  describe('the words of an edit that was not taken go back to the box', () => {
    it('when the request is refused', async () => {
      const slotId = newSlot();
      fetchMock.mockResolvedValueOnce(jsonResponse(409, { error: { code: 'REFUSED', message: 'Not here' } }));

      await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

      expect(slot(slotId).composerRestore).toBe('Edited question');
    });

    it('when the run is refused after it opened', async () => {
      const slotId = newSlot();
      fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_ERROR', { message: NOT_ALLOWED_TEXT, code: NOT_ALLOWED })]));

      await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

      expect(slot(slotId).composerRestore).toBe('Edited question');
    });

    it('when it was sent without a connection', async () => {
      const slotId = newSlot();
      vi.spyOn(window.navigator, 'onLine', 'get').mockReturnValue(false);
      fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));

      await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

      expect(slot(slotId).composerRestore).toBe('Edited question');
    });

    it('to the box they were written in, when the answer is on a slot of its own', async () => {
      const answerSlot = newSlot();
      const box = useChatStore.getState().createSlot('conv-2');
      useChatStore.setState({ activeSlotId: box });
      fetchMock.mockResolvedValueOnce(jsonResponse(409, { error: { code: 'REFUSED', message: 'Not here' } }));

      await streamRegenerateForSlot(answerSlot, 'a1', MODEL, undefined, { query: 'Edited question' });

      expect(slot(box).composerRestore).toBe('Edited question');
      expect(slot(answerSlot).composerRestore ?? null).toBeNull();
    });

    it('not when the connection dropped and the run saved the edit', async () => {
      const slotId = newSlot();
      fetchMock.mockRejectedValueOnce(new TypeError('network error'));
      vi.spyOn(apiClient, 'get').mockResolvedValue(answeredAnew('Edited question'));

      await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

      expect(slot(slotId).composerRestore ?? null).toBeNull();
    });

    it('not on a plain regenerate: there are no words to keep', async () => {
      const slotId = newSlot();
      fetchMock.mockResolvedValueOnce(jsonResponse(409, { error: { code: 'REFUSED', message: 'Not here' } }));

      await streamRegenerateForSlot(slotId, 'a1', MODEL);

      expect(slot(slotId).composerRestore ?? null).toBeNull();
    });
  });

  it.each([
    ['a plain regenerate', undefined],
    ['an edit', { query: 'Edited question' }],
  ])('%s goes with the switches of the project the chat was moved to, or of none', async (_name, edit) => {
    const inP1 = { internalSearch: false, webSearch: true };
    const inP2 = { internalSearch: true, webSearch: false, actions: false };
    const { settings } = useChatStore.getState();
    const askedWith = async (place: () => void) => {
      fetchMock.mockReset();
      fetchMock.mockResolvedValueOnce(jsonResponse(404, {}));
      useChatStore.setState({
        settings: { ...settings, queryMode: 'agent' },
        scopedAgentCapabilities: { 'project:p1': inP1, 'project:p2': inP2 },
        addressProjectId: 'p1',
      });
      const slotId = newSlot();
      place();
      await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, edit);
      return sentBody().agentCapabilities;
    };
    const { confirmChatProject, moveConversationToProject } = useChatStore.getState();
    // Where the chat is could not be read: the address says whose switches.
    expect(await askedWith(() => {})).toEqual(inP1);
    expect(await askedWith(() => confirmChatProject('conv-1', 'p1', 1))).toEqual(inP1);
    expect(await askedWith(() => moveConversationToProject('conv-1', 'p2'))).toEqual(inP2);
    expect(await askedWith(() => moveConversationToProject('conv-1', null))).toEqual(settings.agentCapabilities);
  });

  it('a plain regenerate that fails adds no edit toast', async () => {
    const { useToastStore } = await import('@/lib/store/toast-store');
    useToastStore.getState().clearAll();
    const slotId = newSlot();
    fetchMock.mockResolvedValueOnce(jsonResponse(404, {}));

    await streamRegenerateForSlot(slotId, 'a1', MODEL);

    expect(useToastStore.getState().toasts.map((t) => t.title)).not.toContain("Your edit wasn't saved. Try again.");
  });

  it('puts the stored question back when the run ends in an error', async () => {
    const slotId = newSlot();
    fetchMock.mockImplementationOnce(async () =>
      sseResponse([frame('RUN_ERROR', { message: 'The AI model is not responding right now.', code: 'stream_error' })]),
    );

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    expect(slot(slotId).isStreaming).toBe(false);
    expect(questionOf(slotId)).toBe('Old question');
  });

  describe('a refused run says why, and keeps the answer on screen', () => {
    withTestAdminRefusals();
    const refusal = () => sseResponse([frame('RUN_ERROR', { message: NOT_ALLOWED_TEXT, code: NOT_ALLOWED })]);
    const toastError = () => vi.spyOn(toast, 'error');

    it('an edit: the toast has the server\'s words, the question and the answer go back', async () => {
      const shown = toastError();
      const slotId = newSlot();
      fetchMock.mockImplementationOnce(async () => refusal());

      await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

      expect(shown.mock.calls.map(([title]) => title)).toEqual([NOT_ALLOWED_TEXT]);
      expect(questionOf(slotId)).toBe('Old question');
      expect(getThreadMessagePlainText(slot(slotId).messages[1])).toBe('old answer');
      expect(slot(slotId).isStreaming).toBe(false);
    });

    it('an edit refused in the server\'s own words says those once, and not to try again', async () => {
      const shown = toastError();
      const slotId = newSlot();
      fetchMock.mockResolvedValueOnce(jsonResponse(403, { error: { message: 'You cannot do this here.' } }));

      await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

      expect(shown.mock.calls.map(([title]) => title)).toEqual(['You cannot do this here.']);
      expect(questionOf(slotId)).toBe('Old question');
    });

    it('a plain regenerate says it too', async () => {
      const shown = toastError();
      const slotId = newSlot();
      fetchMock.mockImplementationOnce(async () => refusal());

      await streamRegenerateForSlot(slotId, 'a1', MODEL);

      expect(slot(slotId).regenerateFailure).toMatchObject({ messageId: 'a1', text: NOT_ALLOWED_TEXT, streamError: { code: NOT_ALLOWED } });
      expect(shown).not.toHaveBeenCalled();
      expect(getThreadMessagePlainText(slot(slotId).messages[1])).toBe('old answer');
    });

    it('a request the server refused outright says it too', async () => {
      const shown = toastError();
      const slotId = newSlot();
      fetchMock.mockResolvedValueOnce(jsonResponse(403, { error: { message: 'You cannot do this here.' } }));

      await streamRegenerateForSlot(slotId, 'a1', MODEL);

      expect(slot(slotId).regenerateFailure?.text).toBe('You cannot do this here.');
      expect(shown).not.toHaveBeenCalled();
      expect(getThreadMessagePlainText(slot(slotId).messages[1])).toBe('old answer');
      expect(slot(slotId).isStreaming).toBe(false);
    });

    it('a dropped connection says nothing: the run goes on at the server, and its answer takes the old one\'s place', async () => {
      const shown = toastError();
      const slotId = newSlot();
      fetchMock.mockRejectedValueOnce(new TypeError('network error'));
      vi.spyOn(apiClient, 'get').mockResolvedValue(answeredAnew('Old question'));

      await streamRegenerateForSlot(slotId, 'a1', MODEL);

      expect(shown).not.toHaveBeenCalled();
      expect(getThreadMessagePlainText(slot(slotId).messages[1])).toBe('new answer');
    });
  });

  it('still sends the question when its row is not in the thread', async () => {
    const slotId = newSlot();
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_FINISHED', { result: {} })]));
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: conversationWith('Edited question', 'new answer') },
    });

    await streamRegenerateForSlot(slotId, 'unknown-id', MODEL, undefined, { query: 'Edited question' });

    expect(sentBody().query).toBe('Edited question');
  });

  it('sends the new question to an agent conversation too', async () => {
    const slotId = newSlot();
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'agent-1' });
    fetchMock.mockImplementationOnce(async () =>
      sseResponse([frame('RUN_ERROR', { message: 'stop here', code: 'stream_error' })]),
    );

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    expect(String(fetchMock.mock.calls[0][0])).toContain(
      '/api/v1/agents/agent-1/conversations/conv-1/message/a1/regenerate',
    );
    expect(sentBody().query).toBe('Edited question');
  });

  it('moves the sidebar title when editing the first question renamed the chat', async () => {
    const slotId = newSlot();
    useChatStore.setState({ conversations: [{ id: 'conv-1', title: 'Old question' } as never] });
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_FINISHED', { result: {} })]));
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: { ...conversationWith('Edited question', 'new answer'), title: 'Edited question' } },
    });

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    expect(useChatStore.getState().conversations[0].title).toBe('Edited question');
  });
});

describe('editing a turn that went through a question card', () => {
  const card = { name: 'ask_user_question', questions: [{ question: 'What do you enjoy?', options: [] }] };
  const answers = { q1: { questionUuid: 'q1', selectedOptionIds: ['o1'], userInputs: {} } };
  const pending = { assistantMessageId: 'a1', payload: card, answers, status: 'persisted' } as never;

  function cardSlot(): string {
    const slotId = newSlot();
    const messages = threadWith('Old question');
    messages[1] = {
      ...messages[1],
      metadata: { custom: { messageId: 'a1', persistedAskUserQuestion: card, persistedAskUserQuestionAnswers: answers } },
    } as ThreadMessageLike;
    useChatStore.getState().updateSlot(slotId, { messages, pendingAskUserQuestion: pending });
    return slotId;
  }
  const answerCustom = (id: string) =>
    (slot(id).messages[1].metadata?.custom ?? {}) as Record<string, unknown>;

  it('drops the card from the answer row, and keeps the rest of the row', () => {
    const thread = threadWith('Old');
    thread[1] = { ...thread[1], metadata: { custom: { messageId: 'a1', persistedAskUserQuestion: card, confidence: 'High' } } } as ThreadMessageLike;

    const out = withoutQuestionCard(thread, 'a1');

    expect(out[1].metadata?.custom).toEqual({ messageId: 'a1', confidence: 'High' });
    expect(out[0]).toBe(thread[0]);
  });

  it('leaves other rows and an unknown id alone', () => {
    const thread = threadWith('Old');

    expect(withoutQuestionCard(thread, 'nope')).toEqual(thread);
  });

  it('shows no card while the new answer streams, and none on the new answer', async () => {
    const slotId = cardSlot();
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    fetchMock.mockImplementationOnce(async () => {
      await gate;
      return sseResponse([frame('RUN_FINISHED', { result: {} })]);
    });
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: conversationWith('Edited question', 'new answer') },
    });

    const run = streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
    expect(answerCustom(slotId)).not.toHaveProperty('persistedAskUserQuestion');
    expect(answerCustom(slotId)).not.toHaveProperty('persistedAskUserQuestionAnswers');
    release();
    await run;

    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
    expect(answerCustom(slotId)).not.toHaveProperty('persistedAskUserQuestion');
    expect(slot(slotId).messages.map((m) => getThreadMessagePlainText(m))).toEqual(['Edited question', 'new answer']);
  });

  it('puts the card back when the run fails', async () => {
    const slotId = cardSlot();
    fetchMock.mockResolvedValueOnce(jsonResponse(500, {}));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    expect(slot(slotId).pendingAskUserQuestion).toEqual(pending);
    expect(answerCustom(slotId)).toHaveProperty('persistedAskUserQuestion');
    expect(questionOf(slotId)).toBe('Old question');
  });

  it('puts the card back when a plain regenerate fails', async () => {
    const slotId = cardSlot();
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_ERROR', { message: 'stop', code: 'stream_error' })]));

    await streamRegenerateForSlot(slotId, 'a1', MODEL);

    expect(slot(slotId).pendingAskUserQuestion).toEqual(pending);
    expect(answerCustom(slotId)).toHaveProperty('persistedAskUserQuestion');
  });

  describe('a plain regenerate', () => {
    const newCard = {
      name: 'ask_user_question',
      questions: [{ uuid: 'q-new', question: 'Which quarter?', options: [{ id: 'q3', label: 'Q3' }, { id: 'q4', label: 'Q4' }] }],
    };
    /** The saved turn once the new run asked again: the card rides on the regenerated answer. */
    const askedAgain = () => ({
      ...conversationWith('Old question', ''),
      messages: [
        stored({ _id: 'q1', messageType: 'user_query', content: 'Old question' }),
        stored({
          _id: 'a1',
          messageType: 'bot_response',
          content: '',
          tools: [{ toolName: 'ask_user_question', toolResult: newCard }],
        } as never),
      ],
    });

    it('drops the old card and its answers while the turn is asked again, and sends no question', async () => {
      const slotId = cardSlot();
      let release!: () => void;
      const gate = new Promise<void>((r) => (release = r));
      fetchMock.mockImplementationOnce(async () => {
        await gate;
        return sseResponse([frame('RUN_FINISHED', { result: {} })]);
      });
      vi.spyOn(apiClient, 'get').mockResolvedValueOnce({ data: { conversation: conversationWith('Old question', 'new answer') } });

      const run = streamRegenerateForSlot(slotId, 'a1', MODEL);

      expect(slot(slotId).pendingAskUserQuestion).toBeNull();
      expect(answerCustom(slotId)).not.toHaveProperty('persistedAskUserQuestion');
      expect(answerCustom(slotId)).not.toHaveProperty('persistedAskUserQuestionAnswers');
      release();
      await run;

      expect(sentBody()).not.toHaveProperty('query');
      expect(slot(slotId).pendingAskUserQuestion).toBeNull();
      expect(slot(slotId).messages.map((m) => getThreadMessagePlainText(m))).toEqual(['Old question', 'new answer']);
    });

    it('opens the new card unanswered when the run asks again, not merged into the old one', async () => {
      const slotId = cardSlot();
      let release!: () => void;
      const gate = new Promise<void>((r) => (release = r));
      fetchMock.mockImplementationOnce(async () => {
        await gate;
        return sseResponse([
          frame('CUSTOM', { name: 'ask_user_question', value: { toolData: newCard } }),
          frame('RUN_FINISHED', { result: { answer: '', status: 'waiting_input' } }),
        ]);
      });
      let reload!: () => void;
      const reloaded = new Promise<void>((r) => (reload = r));
      vi.spyOn(apiClient, 'get').mockImplementationOnce(async () => {
        await reloaded;
        return { data: { conversation: askedAgain() } };
      });

      const run = streamRegenerateForSlot(slotId, 'a1', MODEL);
      release();
      await vi.waitFor(() => expect(slot(slotId).pendingAskUserQuestion?.payload).toEqual(newCard));

      // Live, before the reload: only the new question, nothing answered, ready to answer.
      expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ assistantMessageId: 'a1', answers: {}, status: 'pending' });
      expect(slot(slotId).pendingAskUserQuestion).not.toHaveProperty('sentAnswers');
      reload();
      await run;
      await vi.waitFor(() => expect(slot(slotId).isStreaming).toBe(false));

      expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ answers: {}, status: 'pending' });
      expect(slot(slotId).pendingAskUserQuestion?.payload.questions.map((q) => q.question)).toEqual(['Which quarter?']);
      expect(answerCustom(slotId)).not.toHaveProperty('persistedAskUserQuestionAnswers');
    });

    it('keeps the card on screen when the regenerate carries changed answers, and sends them', async () => {
      const slotId = cardSlot();
      let release!: () => void;
      const gate = new Promise<void>((r) => (release = r));
      fetchMock.mockImplementationOnce(async () => {
        await gate;
        return sseResponse([frame('RUN_ERROR', { message: 'stop', code: 'stream_error' })]);
      });

      const run = streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, undefined, 'User selections:\n1. "Q" → B');

      expect(answerCustom(slotId)).toHaveProperty('persistedAskUserQuestion');
      expect(answerCustom(slotId)).toHaveProperty('persistedAskUserQuestionAnswers');
      release();
      await run;

      expect(sentBody().answers).toBe('User selections:\n1. "Q" → B');
      expect(sentBody()).not.toHaveProperty('query');
    });

    it('leaves a card closed by a typed reply alone: only the reply is redone', async () => {
      const slotId = newSlot();
      const messages = threadWith('Old question');
      messages[1] = {
        ...messages[1],
        metadata: { custom: { messageId: 'a1', persistedAskUserQuestion: { ...card, repliedInChat: true } } },
      } as ThreadMessageLike;
      useChatStore.getState().updateSlot(slotId, { messages });
      let release!: () => void;
      const gate = new Promise<void>((r) => (release = r));
      fetchMock.mockImplementationOnce(async () => {
        await gate;
        return sseResponse([frame('RUN_ERROR', { message: 'stop', code: 'stream_error' })]);
      });

      const run = streamRegenerateForSlot(slotId, 'a1', MODEL);

      expect(slot(slotId).messages).toBe(messages);
      expect(answerCustom(slotId)).toHaveProperty('persistedAskUserQuestion');
      release();
      await run;
    });

    it('leaves a row without a card as it was', async () => {
      const slotId = newSlot();
      let release!: () => void;
      const gate = new Promise<void>((r) => (release = r));
      fetchMock.mockImplementationOnce(async () => {
        await gate;
        return sseResponse([frame('RUN_ERROR', { message: 'stop', code: 'stream_error' })]);
      });
      const before = slot(slotId).messages;

      const run = streamRegenerateForSlot(slotId, 'a1', MODEL);

      expect(slot(slotId).messages).toBe(before);
      release();
      await run;
      expect(questionOf(slotId)).toBe('Old question');
    });
  });
});

const FILE_A = { recordId: 'rec-a', recordName: 'a.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v-a' };
const FILE_B = { recordId: 'rec-b', recordName: 'b.png', mimeType: 'image/png', extension: 'png', virtualRecordId: 'v-b' };

describe('editing the files of the question', () => {
  function slotWithFiles(files = [FILE_A]): string {
    const slotId = newSlot();
    const messages = threadWith('Old question');
    messages[0] = { ...messages[0], metadata: { custom: { attachments: files, createdAt: 'then' } } } as ThreadMessageLike;
    useChatStore.getState().updateSlot(slotId, { messages });
    return slotId;
  }
  const questionFiles = (id: string) =>
    (slot(id).messages[0].metadata?.custom as { attachments?: unknown } | undefined)?.attachments;

  it('swaps the files of the question row, and leaves the rest of the row alone', () => {
    const thread = threadWith('Old');
    thread[0] = { ...thread[0], metadata: { custom: { attachments: [FILE_A], createdAt: 'then' } } } as ThreadMessageLike;

    const out = withEditedQuestion(thread, 'a1', 'New', [FILE_B]);

    expect(out[0].metadata?.custom).toEqual({ attachments: [FILE_B], createdAt: 'then' });
    expect(getThreadMessagePlainText(out[0])).toBe('New');
  });

  it('clears the files for an empty list, and keeps them when none are given', () => {
    const thread = threadWith('Old');
    thread[0] = { ...thread[0], metadata: { custom: { attachments: [FILE_A] } } } as ThreadMessageLike;

    expect((withEditedQuestion(thread, 'a1', 'New', [])[0].metadata?.custom as { attachments?: unknown }).attachments).toBeUndefined();
    expect((withEditedQuestion(thread, 'a1', 'New')[0].metadata?.custom as { attachments?: unknown }).attachments).toEqual([FILE_A]);
  });

  it('sends the new files with the question, and shows them before the answer arrives', async () => {
    const slotId = slotWithFiles();
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    fetchMock.mockImplementationOnce(async () => {
      await gate;
      return sseResponse([frame('RUN_FINISHED', { result: {} })]);
    });
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: conversationWith('Edited question', 'new answer') },
    });

    const run = streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question', attachments: [FILE_B] });

    expect(questionFiles(slotId)).toEqual([FILE_B]);
    release();
    await run;

    expect(sentBody()).toMatchObject({ query: 'Edited question', attachments: [FILE_B] });
  });

  it('sends an empty list to remove every file', async () => {
    const slotId = slotWithFiles();
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_ERROR', { message: 'stop', code: 'stream_error' })]));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Old question', attachments: [] });

    expect(sentBody().attachments).toEqual([]);
  });

  it('sends no files when only the text changed, so the stored files stay', async () => {
    const slotId = slotWithFiles();
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_ERROR', { message: 'stop', code: 'stream_error' })]));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question' });

    expect(sentBody()).not.toHaveProperty('attachments');
    expect(questionFiles(slotId)).toEqual([FILE_A]);
  });

  it('puts the stored files back when the request fails', async () => {
    const slotId = slotWithFiles();
    fetchMock.mockResolvedValueOnce(jsonResponse(500, {}));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question', attachments: [FILE_B] });

    expect(questionFiles(slotId)).toEqual([FILE_A]);
    expect(questionOf(slotId)).toBe('Old question');
  });

  it('puts the stored files back when the run ends in an error', async () => {
    const slotId = slotWithFiles();
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_ERROR', { message: 'stop', code: 'stream_error' })]));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question', attachments: [] });

    expect(questionFiles(slotId)).toEqual([FILE_A]);
  });

  it('sends the files to an agent conversation too', async () => {
    const slotId = slotWithFiles();
    useChatStore.getState().updateSlot(slotId, { threadAgentId: 'agent-1' });
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_ERROR', { message: 'stop', code: 'stream_error' })]));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Edited question', attachments: [FILE_B] });

    expect(String(fetchMock.mock.calls[0][0])).toContain('/api/v1/agents/agent-1/');
    expect(sentBody()).toMatchObject({ query: 'Edited question', attachments: [FILE_B] });
  });
});

describe('an edit whose connection drops', () => {
  const EDIT = { query: 'Edited question' };

  /** The edit's run went on and answered: the edited question is on screen all along, and its answer in the end. */
  async function expectFollowed() {
    const slotId = newSlot();
    vi.useFakeTimers();
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue(stillRunning());
    const run = streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, EDIT);
    await vi.advanceTimersByTimeAsync(5_000);
    expect(slot(slotId)).toMatchObject({ isStreaming: true, regenerateMessageId: 'a1', convId: 'conv-1' });
    expect(questionOf(slotId)).toBe('Edited question');

    get.mockResolvedValue(answeredAnew('Edited question'));
    await vi.advanceTimersByTimeAsync(3_000);
    await run;
    expect(slot(slotId)).toMatchObject({ isStreaming: false, regenerateMessageId: null });
    expect(questionOf(slotId)).toBe('Edited question');
    expect(getThreadMessagePlainText(slot(slotId).messages[1])).toBe('new answer');
  }

  afterEach(() => {
    vi.useRealTimers();
  });

  it('reads what the server did back, instead of putting the old question on screen', async () => {
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));

    await expectFollowed();
  });

  it('does the same when the connection drops part-way through the answer', async () => {
    fetchMock.mockImplementationOnce(async () =>
      sseResponse({
        chunks: [frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Two ' })],
        failWith: new TypeError('network error'),
      }),
    );

    await expectFollowed();
  });

  it('does the same when the stream closes without saying how it ended', async () => {
    fetchMock.mockImplementationOnce(async () => sseResponse([frame('TEXT_MESSAGE_START')]));

    await expectFollowed();
  });

  it('keeps the card of the old turn off the screen, and does not bring it back', async () => {
    const slotId = newSlot();
    const card = { name: 'ask_user_question', questions: [{ question: 'What do you enjoy?', options: [] }] };
    const messages = threadWith('Old question');
    messages[1] = {
      ...messages[1],
      metadata: { custom: { messageId: 'a1', persistedAskUserQuestion: card } },
    } as ThreadMessageLike;
    useChatStore.getState().updateSlot(slotId, {
      messages,
      pendingAskUserQuestion: { assistantMessageId: 'a1', payload: card, answers: {}, status: 'persisted' } as never,
    });
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    vi.useFakeTimers();
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue(stillRunning());
    const cardGone = () => {
      expect(slot(slotId).pendingAskUserQuestion).toBeNull();
      expect((slot(slotId).messages[1].metadata?.custom as Record<string, unknown>)).not.toHaveProperty(
        'persistedAskUserQuestion',
      );
    };

    const run = streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, EDIT);
    await vi.advanceTimersByTimeAsync(5_000);
    expect(slot(slotId).isStreaming).toBe(true);
    cardGone();

    get.mockResolvedValue(answeredAnew('Edited question'));
    await vi.advanceTimersByTimeAsync(3_000);
    await run;
    cardGone();
  });

  it('puts the old question back when the server says the run failed', async () => {
    const slotId = newSlot();
    fetchMock.mockImplementationOnce(async () =>
      sseResponse([frame('RUN_ERROR', { message: 'The model is rate limited.', code: 'rate_limit' })]),
    );

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, EDIT);

    expect(questionOf(slotId)).toBe('Old question');
    expect(slot(slotId).remoteRunInProgress).toBe(false);
  });

  it.each([['an edit', EDIT], ['a plain regenerate', undefined]] as const)(
    'reads the chat again when the server saved the answer of %s and only could not show it',
    async (_how, edit) => {
      const shown = vi.spyOn(toast, 'error');
      const slotId = newSlot();
      const message = "The answer was saved, but it couldn't be shown right away.";
      fetchMock.mockImplementationOnce(async () => sseResponse([frame('RUN_ERROR', { message, code: 'answer_saved' })]));

      await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, edit);

      expect(questionOf(slotId)).toBe(edit ? 'Edited question' : 'Old question');
      expect(slot(slotId)).toMatchObject({ isStreaming: false, remoteRunInProgress: true, regenerateFailure: null });
      expect(slot(slotId).composerRestore ?? null).toBeNull();
      expect(shown.mock.calls.map(([title]) => title)).toEqual([message]);
    },
  );

  it('puts the old question back when the server refused the request', async () => {
    const slotId = newSlot();
    fetchMock.mockResolvedValueOnce(jsonResponse(500, {}));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, EDIT);

    expect(questionOf(slotId)).toBe('Old question');
    expect(slot(slotId).remoteRunInProgress).toBe(false);
  });

  it('puts the old question back when the server is busy', async () => {
    const slotId = newSlot();
    fetchMock.mockResolvedValueOnce(jsonResponse(429, {}, { 'retry-after': '5' }));

    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, EDIT);

    expect(questionOf(slotId)).toBe('Old question');
    expect(slot(slotId).remoteRunInProgress).toBe(false);
  });

  it('a plain regenerate that drops is read back the same way', async () => {
    const slotId = newSlot();
    fetchMock.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    vi.spyOn(apiClient, 'get').mockResolvedValue(answeredAnew('Old question'));

    await streamRegenerateForSlot(slotId, 'a1', MODEL);

    expect(slot(slotId).remoteRunInProgress).toBe(false);
    expect(questionOf(slotId)).toBe('Old question');
    expect(getThreadMessagePlainText(slot(slotId).messages[1])).toBe('new answer');
  });
});

describe('editWasNotTaken', () => {
  it('is true for a run the server reported as failed and for a request it refused', () => {
    expect(editWasNotTaken(new ChatStreamError('The model is rate limited.', 'rate_limit'))).toBe(true);
    expect(editWasNotTaken(new StreamError('PipesHub is busy.', 429))).toBe(true);
    expect(editWasNotTaken(sessionExpiredError()), 'no request went out').toBe(true);
  });

  it('is false for a connection that dropped, where the run goes on', () => {
    expect(editWasNotTaken(new StreamError('The connection dropped.'))).toBe(false);
    expect(editWasNotTaken(new TypeError('Failed to fetch'))).toBe(false);
    expect(editWasNotTaken(new Error('The answer was interrupted'))).toBe(false);
    expect(editWasNotTaken(undefined)).toBe(false);
  });
});

describe("regenerating in a plain chat whose source the person can't open any more", () => {
  beforeEach(() => {
    vi.spyOn(KnowledgeHubApi, 'getNodeChildren').mockRejectedValue(new Error('no answer'));
    useChatStore.setState({ collectionMetaCache: { lost: { name: '', nodeType: 'app', connector: 'KB', unavailable: true } } });
  });

  it('sends the other sources only', async () => {
    fetchMock.mockResolvedValueOnce(sseResponse([frame('RUN_FINISHED', { result: {} })]));
    await streamRegenerateForSlot(newSlot(), 'a1', MODEL, { apps: ['lost', 'open'], kb: [] });
    expect(sentBody().filters).toEqual({ apps: ['open'], kb: [] });
  });

  it('goes out without the closed one when internal search is off', async () => {
    const { settings } = useChatStore.getState();
    useChatStore.setState({
      settings: { ...settings, queryMode: 'agent', agentCapabilities: { ...settings.agentCapabilities, internalSearch: false } },
    });
    fetchMock.mockResolvedValueOnce(sseResponse([frame('RUN_FINISHED', { result: {} })]));
    await streamRegenerateForSlot(newSlot(), 'a1', MODEL, { apps: ['lost'], kb: [] });
    expect(sentBody()).toMatchObject({ agentCapabilities: { internalSearch: false } });
    expect(sentBody()).not.toHaveProperty('filters');
  });

  it.each([
    ['a plain regenerate', undefined],
    ['an edit', { query: 'Edited question' }],
  ])('%s goes with the switches it was checked with, though the chat is placed while the models load', async (_name, edit) => {
    const { settings, moveConversationToProject } = useChatStore.getState();
    useChatStore.setState({
      settings: { ...settings, queryMode: 'agent', agentCapabilities: { ...settings.agentCapabilities, internalSearch: true } },
      scopedAgentCapabilities: { 'project:p1': { internalSearch: false, webSearch: true } },
      addressProjectId: 'p1',
    });
    const models = vi.spyOn(ChatApi, 'fetchOrgLlmCatalog').mockImplementation(async () => {
      moveConversationToProject('conv-1', null);
      throw new Error('no list');
    });
    fetchMock.mockResolvedValueOnce(sseResponse([frame('RUN_FINISHED', { result: {} })]));

    await streamRegenerateForSlot(newSlot(), 'a1', undefined, { apps: ['lost'], kb: [] }, edit);

    expect(models).toHaveBeenCalled();
    // No source is left, so with internal search on it would look in everything.
    expect(sentBody()).toMatchObject({ agentCapabilities: { internalSearch: false } });
    expect(sentBody()).not.toHaveProperty('filters');
  });

  it('sends nothing when no other is left, and gives an edit back to the box', async () => {
    const slotId = newSlot();
    await streamRegenerateForSlot(slotId, 'a1', MODEL, { apps: ['lost'], kb: [] }, { query: 'New question' });
    expect(fetchMock).not.toHaveBeenCalled();
    expect(questionOf(slotId)).toBe('Old question');
    expect(slot(slotId)).toMatchObject({ composerRestore: 'New question' });
  });

  it('asks about it once more first, and goes on when it opens again', async () => {
    vi.mocked(KnowledgeHubApi.getNodeChildren).mockResolvedValue({} as never);
    fetchMock.mockResolvedValueOnce(sseResponse([frame('RUN_FINISHED', { result: {} })]));
    await streamRegenerateForSlot(newSlot(), 'a1', MODEL, { apps: ['lost'], kb: [] });
    expect(sentBody().filters).toEqual({ apps: ['lost'], kb: [] });
  });

  it('is asked once when it is asked for twice during that check', async () => {
    vi.mocked(KnowledgeHubApi.getNodeChildren).mockResolvedValue({} as never);
    fetchMock.mockImplementation(async () => sseResponse([frame('RUN_FINISHED', { result: {} })]));
    const slotId = newSlot();
    const again = () => streamRegenerateForSlot(slotId, 'a1', MODEL, { apps: ['lost'], kb: [] });
    await Promise.all([again(), again()]);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });
});
