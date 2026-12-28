/**
 * A chat turn end to end: `streamMessageForSlot` → `ChatApi.streamMessage` →
 * the SSE transport → the AG-UI handler → the slot in the chat store. Only
 * `fetch` is faked, so these cover what a person sees in the thread while an
 * answer streams, when it finishes, and when it fails.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import {
  installMemoryStorage,
  jsonResponse,
  jwtExpiringIn,
  sseFrame,
  sseResponse,
  type StreamPlan,
} from '@/lib/api/__tests__/sse-response';
import type { StreamChatRequest, ConversationMessage, MessagePart } from '../types';

installMemoryStorage();

vi.mock('@/config', async (importOriginal) => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  const rules = await vi.importActual<typeof import('@/app/(main)/chat/approval-ask-rules')>('@/app/(main)/chat/approval-ask-rules');
  const runErrors = await vi.importActual<typeof import('@/app/(main)/chat/run-error-extras')>('@/app/(main)/chat/run-error-extras');
  const { chatExtension, chatSlots } = await importOriginal<typeof import('@/config')>();
  return { useAuthStore: auth.useAuthStore, approvalAskRules: rules.approvalAskRules, runErrorExtras: runErrors.runErrorExtras, logoutAndRedirect: vi.fn(), chatExtension, chatSlots };
});

const { useAuthStore } = await import('@/config');
const { useChatStore } = await import('../store');
const { streamMessageForSlot, streamRegenerateForSlot, loadOlderMessagesForSlot, cancelStreamForSlot } = await import('../streaming');
const { drawnRows } = await import('../utils/older-rows');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { CHAT_STREAM_ERROR_MESSAGES } = await import('@/lib/api/stream-errors');
const { getThreadMessagePlainText, loadHistoricalMessages } = await import('../runtime');
const { apiClient } = await import('@/lib/api');
const { ErrorType, busyMessage } = await import('@/lib/api/api-error');
const { useToastStore } = await import('@/lib/store/toast-store');
const { clearSessionCache } = await import('@/lib/api/session-cache');
const { chatExtension } = await import('@/config');

const fetchMock = vi.fn<typeof fetch>();
const initialState = useChatStore.getState();

function frame(type: string, fields: Record<string, unknown> = {}): string {
  return sseFrame(type, { type, ...fields });
}

function storedMessage(overrides: Partial<ConversationMessage>): ConversationMessage {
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

function finishedConversation(answer: string) {
  return {
    _id: 'conv-real',
    title: 'Quarterly revenue',
    createdAt: '2026-09-18T00:00:00.000Z',
    updatedAt: '2026-09-18T00:00:00.000Z',
    isShared: false,
    status: 'complete',
    modelInfo: { modelKey: 'm1', modelName: 'gpt-5' },
    messages: [
      storedMessage({ _id: 'q1', messageType: 'user_query', content: 'What was Q3 revenue?' }),
      storedMessage({ _id: 'a1', messageType: 'bot_response', content: answer }),
    ],
  };
}

const Q = 'What was Q3 revenue?';

function request(overrides: Partial<StreamChatRequest> = {}): StreamChatRequest {
  return {
    query: 'What was Q3 revenue?',
    modelKey: 'm1',
    modelName: 'gpt-5',
    modelFriendlyName: 'GPT-5',
    chatMode: 'quick',
    filters: { apps: [], kb: [] },
    ...overrides,
  } as StreamChatRequest;
}

function newSlot(convId: string | null = null): string {
  const slotId = useChatStore.getState().createSlot(convId);
  useChatStore.setState({ activeSlotId: slotId });
  return slotId;
}

const slot = (id: string) => useChatStore.getState().slots[id];
/** Ids of the assistant rows that carry the partial-search note. */
const degradedRows = (id: string) =>
  slot(id).messages
    .filter((m) => m.role === 'assistant' && (m.metadata?.custom as { searchDegraded?: boolean } | undefined)?.searchDegraded === true)
    .map((m) => m.id);
const regenOptions = { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' };
const degradedSlot = () => {
  const slotId = newSlot('conv-1');
  useChatStore.getState().updateSlot(slotId, {
    messages: [
      { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
      { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }], metadata: { custom: { searchDegraded: true } } },
    ],
  });
  return slotId;
};
/** The same old answer under a row id that differs from its backend message id (the id regenerate names). */
const degradedSlotWithBackendId = () => {
  const slotId = newSlot('conv-1');
  useChatStore.getState().updateSlot(slotId, {
    messages: [
      { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
      { id: 'row-a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }], metadata: { custom: { messageId: 'a1', searchDegraded: true } } },
    ],
  });
  return slotId;
};


const texts = (id: string) => slot(id).messages.map((m) => [m.role, getThreadMessagePlainText(m)]);

function respondWith(plan: StreamPlan | string[] | Response) {
  if (plan instanceof Response) {
    fetchMock.mockResolvedValueOnce(plan);
    return;
  }
  const p = Array.isArray(plan) ? { chunks: plan } : plan;
  fetchMock.mockImplementationOnce(async (_url, init) => sseResponse({ ...p, signal: init?.signal }));
}

beforeEach(() => {
  fetchMock.mockReset();
  vi.stubGlobal('fetch', fetchMock);
  useAuthStore.setState({ accessToken: jwtExpiringIn(3600) });
  useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
  useToastStore.getState().clearAll();
  // The chat only ever runs on /chat; whether a finished answer is "in view" depends on it.
  window.history.replaceState(null, '', '/chat/');
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
});

afterEach(() => {
  vi.unstubAllGlobals();
  vi.restoreAllMocks();
});

describe('a new conversation, start to finish', () => {
  it('shows the question and a placeholder at once, then the saved thread when the run finishes', async () => {
    const slotId = newSlot();
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    fetchMock.mockImplementationOnce(async () => {
      await gate;
      return sseResponse([
        frame('CUSTOM', { name: 'conversation_created', value: { conversationId: 'conv-real', title: 'Quarterly revenue' } }),
        frame('TEXT_MESSAGE_START'),
        frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was ' }),
        frame('TEXT_MESSAGE_CONTENT', { delta: '$4.2M.' }),
        frame('TEXT_MESSAGE_END'),
        frame('RUN_FINISHED', { result: { conversation: finishedConversation('Revenue was $4.2M.') } }),
      ]);
    });

    const run = streamMessageForSlot(slotId, Q, request());

    expect(slot(slotId).isStreaming).toBe(true);
    expect(texts(slotId)).toEqual([
      ['user', 'What was Q3 revenue?'],
      ['assistant', ''],
    ]);
    expect(useChatStore.getState().pendingConversations[slotId]).toBeDefined();

    release();
    await run;

    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(s.streamingContent).toBe('');
    expect(s.runId).toBeNull();
    expect(s.convId).toBe('conv-real');
    expect(texts(slotId)).toEqual([
      ['user', 'What was Q3 revenue?'],
      ['assistant', 'Revenue was $4.2M.'],
    ]);
    // The sidebar row moves from "generating" to the saved conversation.
    expect(useChatStore.getState().pendingConversations[slotId]).toBeUndefined();
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['conv-real']);
  });

  it('keeps the empty scope of a project question asked with every source off on the question, for the next one', async () => {
    const appliedOf = (id: string) =>
      (slot(id).messages.find((m) => m.role === 'user')?.metadata?.custom as { appliedFilters?: unknown } | undefined)?.appliedFilters;
    const empty = { apps: [], kb: [] };
    respondWith([frame('RUN_FINISHED', { result: { conversation: finishedConversation('Revenue was $4.2M.') } })]);
    const off = newSlot();
    const run = streamMessageForSlot(off, Q, { ...request(), filters: empty, noSources: true, appliedFilters: empty });
    expect(appliedOf(off)).toEqual(empty);
    await run;

    respondWith([frame('RUN_FINISHED', { result: { conversation: finishedConversation('Revenue was $4.2M.') } })]);
    const plain = newSlot();
    const plainRun = streamMessageForSlot(plain, Q, { ...request(), filters: empty });
    expect(appliedOf(plain)).toBeUndefined();
    await plainRun;
  });

  it("keeps an answer that finishes after sign-out out of the next person's Recents", async () => {
    const slotId = newSlot();
    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    fetchMock.mockImplementationOnce(async () => {
      await gate;
      return sseResponse([
        frame('CUSTOM', { name: 'conversation_created', value: { conversationId: 'conv-real', title: 'Quarterly revenue' } }),
        frame('RUN_FINISHED', { result: { conversation: finishedConversation('Revenue was $4.2M.') } }),
      ]);
    });
    const run = streamMessageForSlot(slotId, Q, request());
    expect(useChatStore.getState().pendingConversations[slotId]).toBeDefined();

    clearSessionCache();
    const nextPersonsChat = { id: 'b1', title: 'B', createdAt: '', updatedAt: '', isShared: false, sharedWith: [] };
    const page1 = { page: 1, limit: 10, totalCount: 1, totalPages: 1, hasNextPage: false, hasPrevPage: false };
    useChatStore.getState().setSidebarLists({
      owned: { conversations: [nextPersonsChat], pagination: page1 },
      shared: { conversations: [], pagination: page1 },
      excludeProjectChats: false,
    });
    release();
    await run.catch(() => undefined);
    await vi.waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1));

    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['b1']);
    expect(useChatStore.getState().slots).toEqual({});
  });

  it('puts the degraded-search note on the answer it belongs to, and the next answer does not inherit it', async () => {
    const slotId = newSlot();
    const finish = (meta: Record<string, unknown>) => respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was $4.2M.' }),
      frame('TEXT_MESSAGE_END'),
      frame('RUN_FINISHED', { result: { conversation: finishedConversation('Revenue was $4.2M.'), meta } }),
    ]);

    finish({ searchDegraded: true });
    await streamMessageForSlot(slotId, Q, request());
    expect(degradedRows(slotId)).toHaveLength(1);

    let release!: () => void;
    const gate = new Promise<void>((r) => (release = r));
    const secondTurn = {
      ...finishedConversation('x'),
      messages: [
        ...finishedConversation('x').messages,
        storedMessage({ _id: 'q2', messageType: 'user_query', content: 'And Q4?' }),
        storedMessage({ _id: 'a2', messageType: 'bot_response', content: 'Q4 was lower.' }),
      ],
    };
    fetchMock.mockImplementationOnce(async () => { await gate; return sseResponse([frame('RUN_FINISHED', { result: { conversation: secondTurn, meta: {} } })]); });
    const earlier = degradedRows(slotId);
    const next = streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-real' }));
    release();
    await next;
    // the new answer has no note of its own and the earlier one keeps its note
    expect(earlier).toEqual(['a1']);
    expect(degradedRows(slotId)).toEqual(['a1']);
  });

  it('keeps the access notices on the answer they came with, and a later answer without them does not inherit them', async () => {
    const slotId = newSlot();
    const noticesOf = () => slot(slotId).messages
      .filter((m) => m.role === 'assistant')
      .map((m) => (m.metadata?.custom as { accessNotices?: unknown } | undefined)?.accessNotices ?? null);
    const notices = [{ code: 'connector_syncing', connectorId: 'c1', connectorName: 'Jira' }];
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was $4.2M.' }),
      frame('TEXT_MESSAGE_END'),
      frame('RUN_FINISHED', { result: { conversation: finishedConversation('Revenue was $4.2M.'), meta: { accessNotices: notices } } }),
    ]);
    await streamMessageForSlot(slotId, Q, request());
    expect(noticesOf()).toEqual([notices]);
    expect(degradedRows(slotId)).toEqual([]);

    const secondTurn = {
      ...finishedConversation('x'),
      messages: [
        ...finishedConversation('x').messages,
        storedMessage({ _id: 'q2', messageType: 'user_query', content: 'And Q4?' }),
        storedMessage({ _id: 'a2', messageType: 'bot_response', content: 'Q4 was lower.' }),
      ],
    };
    respondWith([frame('RUN_FINISHED', { result: { conversation: secondTurn, meta: {} } })]);
    await streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-real' }));
    expect(noticesOf()).toEqual([notices, null]);
  });

  it('ignores an artifact event with no payload instead of failing the run', async () => {
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', { name: 'artifact' }),
      frame('RUN_FINISHED', { result: { conversation: finishedConversation('ok') } }),
    ]);
    await streamMessageForSlot(slotId, Q, request());

    expect(slot(slotId).error).toBeFalsy();
    expect(texts(slotId)).toContainEqual(['assistant', 'ok']);
  });

  it('settles the turn and reloads the saved thread when a new message finishes without the conversation', async () => {
    const slotId = newSlot('conv-1');
    respondWith([frame('TEXT_MESSAGE_START'), frame('RUN_FINISHED', { result: {} })]);
    const get = vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: { ...finishedConversation('saved answer'), id: 'conv-1' } },
    });
    await streamMessageForSlot(slotId, Q, request());

    await vi.waitFor(() => expect(texts(slotId)).toContainEqual(['assistant', 'saved answer']));
    expect(get.mock.calls[0][0]).toBe('/api/v1/conversations/conv-1/');
    expect(slot(slotId).error).toBeFalsy();
    expect(slot(slotId).isStreaming).toBe(false);
  });

  it('keeps a newer turn when the reload of an earlier settled turn arrives late', async () => {
    const slotId = newSlot('conv-1');
    respondWith([frame('TEXT_MESSAGE_START'), frame('RUN_FINISHED', { result: {} })]);
    let deliverReload: (value: unknown) => void = () => {};
    vi.spyOn(apiClient, 'get').mockReturnValueOnce(new Promise((resolve) => { deliverReload = resolve; }));
    await streamMessageForSlot(slotId, Q, request());

    respondWith([frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation('newer answer'), _id: 'conv-1' } } })]);
    await streamMessageForSlot(slotId, 'And Q4?', request({ query: 'And Q4?' }));
    expect(texts(slotId)).toContainEqual(['assistant', 'newer answer']);

    deliverReload({ data: { conversation: { ...finishedConversation('stale answer'), id: 'conv-1' } } });
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(texts(slotId)).toContainEqual(['assistant', 'newer answer']);
    expect(texts(slotId)).not.toContainEqual(['assistant', 'stale answer']);
  });

  it('keeps the streamed answer and drops the generating row when that reload fails', async () => {
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', { name: 'conversation_created', value: { conversationId: 'conv-1', title: 'Quarterly revenue' } }),
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was $4.2M.' }),
      frame('RUN_FINISHED', { result: {} }),
    ]);
    vi.spyOn(apiClient, 'get').mockRejectedValueOnce(new Error('offline'));
    await streamMessageForSlot(slotId, Q, request());

    await vi.waitFor(() => expect(useChatStore.getState().pendingConversations[slotId]).toBeUndefined());
    expect(texts(slotId)).toContainEqual(['assistant', 'Revenue was $4.2M.']);
    expect(slot(slotId).convId).toBe('conv-1');
    expect(slot(slotId).isTemp).toBe(false);
  });

  it('files the new chat in the sidebar and restarts paging from the reloaded page', async () => {
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', { name: 'conversation_created', value: { conversationId: 'conv-1', title: 'Quarterly revenue' } }),
      frame('RUN_FINISHED', { result: {} }),
    ]);
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: {
        conversation: {
          ...finishedConversation('saved answer'),
          id: 'conv-1',
          pagination: { page: 1, limit: 20, totalCount: 30, totalPages: 2, hasNextPage: true, hasPrevPage: false },
        },
      },
    });
    await streamMessageForSlot(slotId, Q, request());

    await vi.waitFor(() => expect(texts(slotId)).toContainEqual(['assistant', 'saved answer']));
    expect(useChatStore.getState().pendingConversations[slotId]).toBeUndefined();
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['conv-1']);
    expect(slot(slotId).messagePagination).toEqual({ currentPage: 1, hasOlderMessages: true, isLoadingOlder: false });
  });

  it('posts to the new-conversation endpoint with a run id that a Stop can target', async () => {
    const slotId = newSlot();
    respondWith([frame('RUN_FINISHED', { result: { conversation: finishedConversation('ok') } })]);
    await streamMessageForSlot(slotId, Q, request({ filters: { apps: ['', 'app-1'], kb: [] } }));

    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('/api/v1/conversations/stream?frame=turn');
    const body = JSON.parse(String(init?.body));
    expect(body).toMatchObject({ query: 'What was Q3 revenue?', protocol: 'agui', filters: { apps: ['app-1'], kb: [] } });
    expect(body.runId).toMatch(/^[0-9a-f-]{36}$/);
  });

  it('sends a selection made only of a folder or a record group, and no empty keys', async () => {
    const slotId = newSlot();
    respondWith([frame('RUN_FINISHED', { result: { conversation: finishedConversation('ok') } })]);
    await streamMessageForSlot(
      slotId,
      Q,
      request({ filters: { apps: [], kb: [], recordGroups: [], records: ['folder-1'] } }),
    );

    const body = JSON.parse(String(fetchMock.mock.calls[0][1]?.body));
    expect(body.filters).toEqual({ apps: [], kb: [], records: ['folder-1'] });
  });

  it('streams answer text into the slot as it arrives', async () => {
    const slotId = newSlot();
    respondWith({
      chunks: [frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue ' })],
      hang: true,
    });
    const run = streamMessageForSlot(slotId, Q, request());

    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Revenue '));
    expect(slot(slotId).isStreaming).toBe(true);

    slot(slotId).abortController?.abort();
    await run;
  });

  it('keeps thinking when connected, rather than showing the server\'s technical message or a second wording', async () => {
    const slotId = newSlot();
    respondWith({
      chunks: [frame('CUSTOM', { name: 'conversation_created', value: { conversationId: 'conv-real', message: 'SSE connection established' } })],
      hang: true,
    });
    const run = streamMessageForSlot(slotId, Q, request());

    await vi.waitFor(() => expect(slot(slotId).currentStatusMessage?.message).toBe('Thinking…'));

    slot(slotId).abortController?.abort();
    await run;
  });
});

describe('text that turns out to be narration', () => {
  it('leaves the answer and enters the trail in one update, never missing from both or shown in both', async () => {
    // Every flush is due at once: the callbacks of one event must still reach the store together.
    let clock = Date.now();
    vi.spyOn(Date, 'now').mockImplementation(() => (clock += 50));
    const slotId = newSlot();
    const seen: { text: string; settled: boolean }[] = [];
    const stop = useChatStore.subscribe((state) => {
      const s = state.slots[slotId];
      if (!s?.isStreaming) return;
      const settled = (s.streamingParts ?? []).some((p) => p.type === 'text' && p.settled && p.content?.includes('handbook'));
      seen.push({ text: s.streamingContent, settled });
    });
    respondWith({
      chunks: [
        frame('TEXT_MESSAGE_START', { messageId: 'm1' }) + frame('TEXT_MESSAGE_CONTENT', { delta: "I'll search the handbook." }),
        frame('TOOL_CALL_START', { toolCallId: 't1', toolCallName: 'search' }),
      ],
      hang: true,
    });
    const run = streamMessageForSlot(slotId, Q, request());
    await vi.waitFor(() => expect(seen.some((s) => s.settled)).toBe(true));
    stop();

    const from = seen.findIndex((s) => s.text.includes('handbook'));
    expect(from).toBeGreaterThanOrEqual(0);
    for (const s of seen.slice(from)) {
      expect(s.text.includes('handbook') !== s.settled).toBe(true);
    }
    slot(slotId).abortController?.abort();
    await run;
  });
});

describe('an existing conversation', () => {
  it('posts to that conversation and moves it to the top of the sidebar', async () => {
    const slotId = newSlot('conv-old');
    useChatStore.setState({
      conversations: [
        { id: 'conv-other', title: 'Other' } as never,
        { id: 'conv-old', title: 'Old' } as never,
      ],
    });
    respondWith([frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation('ok'), _id: 'conv-old' } } })]);

    await streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-old' }));

    expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/conversations/conv-old/messages/stream?frame=turn');
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['conv-old', 'conv-other']);
    expect(slot(slotId).isStreaming).toBe(false);
  });

  it("leaves an earlier turn's activity timeline alone when a later turn finishes", async () => {
    const slotId = newSlot('conv-real');
    const conversation = {
      ...finishedConversation('Second answer.'),
      messages: [
        storedMessage({ _id: 'q1', messageType: 'user_query', content: 'First question' }),
        storedMessage({
          _id: 'a1',
          messageType: 'bot_response',
          content: 'First answer.',
          parts: [{
            type: 'tool_call',
            toolCallId: 'old-call',
            toolName: 'confluence_search',
            status: 'completed',
          }],
        }),
        storedMessage({ _id: 'q2', messageType: 'user_query', content: Q }),
        storedMessage({ _id: 'a2', messageType: 'bot_response', content: 'Second answer.' }),
      ],
    };
    respondWith([
      frame('TOOL_CALL_START', { runId: 'root', toolCallId: 'call-1', toolCallName: 'jira_search' }),
      frame('TOOL_CALL_RESULT', { runId: 'root', toolCallId: 'call-1', content: '3 issues', status: 'completed' }),
      frame('TEXT_MESSAGE_START', { runId: 'root' }),
      frame('TEXT_MESSAGE_CONTENT', { runId: 'root', delta: 'Second answer.' }),
      frame('TEXT_MESSAGE_END', { runId: 'root' }),
      frame('RUN_FINISHED', { result: { conversation } }),
    ]);

    await streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-real' }));

    const earlier = slot(slotId).messages.find((m) => m.id === 'a1');
    const earlierCustom = earlier?.metadata?.custom as { persistedParts?: MessagePart[] } | undefined;
    expect((earlierCustom?.persistedParts ?? []).map((p) => p.toolName)).toEqual(['confluence_search']);
  });
});

describe('when the answer fails', () => {
  it('keeps an answer the run gave before an added message, with the message', async () => {
    const slotId = newSlot();
    const input = { messageSeq: 1, content: 'And 2 + 100?', runId: 'root' };
    respondWith([
      frame('RUN_STARTED', { runId: 'root' }),
      frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm1' }),
      frame('TEXT_MESSAGE_CONTENT', { runId: 'root', messageId: 'm1', delta: 'An essay.' }),
      frame('TEXT_MESSAGE_END', { runId: 'root', messageId: 'm1' }),
      frame('CUSTOM', { name: 'user_input', value: input, runId: 'root' }),
      frame('TEXT_MESSAGE_START', { runId: 'root', messageId: 'm2' }),
      frame('TEXT_MESSAGE_CONTENT', { runId: 'root', messageId: 'm2', delta: 'Half of' }),
      frame('RUN_ERROR', { message: 'It kept failing.', code: 'quarantined' }),
    ]);

    await streamMessageForSlot(slotId, Q, request());

    const failed = slot(slotId).messages.at(-1);
    const kept = (failed?.metadata?.custom as { persistedParts?: MessagePart[] }).persistedParts ?? [];
    expect(kept.map((part) => [part.type, part.content])).toEqual([
      ['text', 'An essay.'],
      ['user_input', 'And 2 + 100?'],
    ]);
  });

  it("replaces the empty placeholder with the server's error", async () => {
    const slotId = newSlot();
    respondWith([
      frame('RUN_ERROR', { message: 'The AI model is not responding right now. Try another model or try again later.', code: 'stream_error' }),
    ]);

    await streamMessageForSlot(slotId, Q, request());

    expect(texts(slotId)).toEqual([
      ['user', 'What was Q3 revenue?'],
      ['assistant', 'The AI model is not responding right now. Try another model or try again later.'],
    ]);
    expect(slot(slotId).isStreaming).toBe(false);
    expect(useChatStore.getState().pendingConversations[slotId]).toBeUndefined();
  });

  it('keeps the error code and details so the thread can offer a fix', async () => {
    const slotId = newSlot();
    const details = { agentId: 'a-1', serviceAccount: false, servers: [{ instanceId: 'inst-1', name: 'GitHub', problem: 'not_connected' }] };
    respondWith([frame('RUN_ERROR', { message: 'Connect GitHub first.', code: 'mcp_server_config_missing', details })]);

    await streamMessageForSlot(slotId, Q, request());

    const reply = slot(slotId).messages[1];
    expect(getThreadMessagePlainText(reply)).toBe('Connect GitHub first.');
    expect(reply.metadata?.custom?.streamError).toEqual({ code: 'mcp_server_config_missing', details, source: 'run' });
  });

  it('says PipesHub is busy when the request is rate limited', async () => {
    const slotId = newSlot();
    respondWith(jsonResponse(429, {}, { 'retry-after': '3' }));
    await streamMessageForSlot(slotId, Q, request());
    expect(texts(slotId)[1]).toEqual(['assistant', busyMessage(3)]);
  });

  it('keeps no half-answer and says it was interrupted when the connection drops', async () => {
    const slotId = newSlot();
    respondWith({
      chunks: [frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was' })],
      failWith: new TypeError('network error'),
    });

    await streamMessageForSlot(slotId, Q, request());

    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(s.streamingContent).toBe('');
    expect(texts(slotId)[1]).toEqual(['assistant', CHAT_STREAM_ERROR_MESSAGES.interrupted]);
  });

  it('says the answer was interrupted when the connection closes without finishing', async () => {
    // A proxy can end the response cleanly mid-answer. Before this was
    // handled, the turn stayed "streaming" forever: Stop showing, no answer,
    // and the sidebar entry stuck on "generating".
    const slotId = newSlot();
    respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was' })]);

    await streamMessageForSlot(slotId, Q, request());

    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(s.runId).toBeNull();
    expect(texts(slotId)[1]).toEqual(['assistant', CHAT_STREAM_ERROR_MESSAGES.interrupted]);
    expect(useChatStore.getState().pendingConversations[slotId]).toBeUndefined();
  });

  it('does not report an interruption for a run the person stopped', async () => {
    const slotId = newSlot();
    respondWith({ chunks: [frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Rev' })], hang: true });
    const run = streamMessageForSlot(slotId, Q, request());
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Rev'));
    slot(slotId).abortController?.abort();
    await run;
    expect(texts(slotId).map(([, text]) => text)).not.toContain(CHAT_STREAM_ERROR_MESSAGES.interrupted);
  });

  it('ends the turn as interrupted when the server aborts a run nobody stopped', async () => {
    // Before, this frame counted as a finished turn, so with no Stop (and no
    // grace timer) the turn stayed streaming: Stop showing, sidebar "generating".
    const slotId = newSlot();
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was' }),
      frame('RUN_ERROR', { message: 'aborted', code: 'abort' }),
    ]);

    await streamMessageForSlot(slotId, Q, request());

    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(s.stopping).toBe(false);
    expect(s.runId).toBeNull();
    expect(s.streamingContent).toBe('');
    expect(texts(slotId)).toEqual([
      ['user', Q],
      ['assistant', CHAT_STREAM_ERROR_MESSAGES.interrupted],
    ]);
    expect(useChatStore.getState().pendingConversations[slotId]).toBeUndefined();
  });
});

describe('Stop, when the stream then closes without a terminal frame', () => {
  /** A body the test closes by hand, the way a server ends a response. */
  function openBody(...frames: string[]) {
    let close!: (...lastFrames: string[]) => void;
    const encoder = new TextEncoder();
    const body = new ReadableStream<Uint8Array>({
      start(controller) {
        for (const f of frames) controller.enqueue(encoder.encode(f));
        close = (...lastFrames) => {
          for (const f of lastFrames) controller.enqueue(encoder.encode(f));
          controller.close();
        };
      },
    });
    fetchMock.mockResolvedValueOnce(new Response(body, { status: 200 }));
    return (...lastFrames: string[]) => close(...lastFrames);
  }

  afterEach(() => {
    vi.useRealTimers();
  });

  // Stop only posts a cancel and waits STOP_GRACE_MS before aborting, so
  // the request signal is still live when the connection closes.
  it('keeps the partial answer as a stopped reply, with no interrupted error', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = newSlot('conv-1');
    const close = openBody(frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was' }));
    const run = streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-1' }));
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Revenue was'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    expect(slot(slotId).stopping).toBe(true);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);

    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(texts(slotId)).toEqual([
      ['user', Q],
      ['assistant', 'Revenue was'],
    ]);
    expect(s.messages[1].metadata?.custom?.status).toBe('stopped');
  });

  it('keeps the old answer\'s degraded-search note when a regenerate is stopped before any text arrives', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = degradedSlot();
    const close = openBody();
    const run = streamRegenerateForSlot(slotId, 'a1', regenOptions);
    await vi.waitFor(() => expect(slot(slotId).regenerateMessageId).toBe('a1'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);

    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(texts(slotId)[1]).toEqual(['assistant', 'old answer']);
    expect(degradedRows(slotId)).toEqual(['a1']);
  });

  it('drops the old note when the stopped regenerate had already replaced the answer with streamed text', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = degradedSlot();
    const close = openBody(frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new text' }));
    const run = streamRegenerateForSlot(slotId, 'a1', regenOptions);
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('new text'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);

    expect(texts(slotId)[1]).toEqual(['assistant', 'new text']);
    expect(degradedRows(slotId)).toEqual([]);
  });

  it('keeps the old answer\'s degraded-search note when a regenerate with no run id is cancelled', async () => {
    const slotId = degradedSlot();
    const close = openBody();
    const run = streamRegenerateForSlot(slotId, 'a1', regenOptions);
    await vi.waitFor(() => expect(slot(slotId).regenerateMessageId).toBe('a1'));
    useChatStore.getState().updateSlot(slotId, { runId: null });

    cancelStreamForSlot(slotId);
    close();
    await run;

    expect(slot(slotId).isStreaming).toBe(false);
    expect(degradedRows(slotId)).toEqual(['a1']);
  });

  it('stopped before any text, the old answer under a different row id keeps its note', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = degradedSlotWithBackendId();
    const close = openBody();
    const run = streamRegenerateForSlot(slotId, 'a1', regenOptions);
    await vi.waitFor(() => expect(slot(slotId).regenerateMessageId).toBe('a1'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);

    expect(texts(slotId)[1]).toEqual(['assistant', 'old answer']);
    expect(degradedRows(slotId)).toEqual(['row-a1']);
  });

  it('stopped after text, the answer under a different row id is replaced by the streamed text and drops the old note', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = degradedSlotWithBackendId();
    const close = openBody(frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new text' }));
    const run = streamRegenerateForSlot(slotId, 'a1', regenOptions);
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('new text'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);

    expect(texts(slotId)[1]).toEqual(['assistant', 'new text']);
    expect(degradedRows(slotId)).toEqual([]);
  });


  it('does not put the note on an earlier answer when a new turn is stopped before it produced a reply', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = degradedSlot();
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    const stoppedTurn = {
      ...finishedConversation('x'),
      messages: [
        ...finishedConversation('x').messages,
        storedMessage({ _id: 'q2', messageType: 'user_query', content: 'And Q4?' }),
      ],
    };
    const close = openBody();
    const run = streamMessageForSlot(slotId, 'And Q4?', request({ query: 'And Q4?', conversationId: 'conv-1' }));
    await vi.waitFor(() => expect(slot(slotId).isStreaming).toBe(true));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close(frame('RUN_FINISHED', { result: { conversation: stoppedTurn, meta: { searchDegraded: true } } }));
    await run;
    await vi.advanceTimersByTimeAsync(5_000);

    expect(degradedRows(slotId)).toEqual([]);
  });

  it('keeps the partial answer as a stopped reply when the Stop comes back as an abort RUN_ERROR', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = newSlot('conv-1');
    const close = openBody(frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was' }));
    const run = streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-1' }));
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Revenue was'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close(frame('RUN_ERROR', { message: 'aborted', code: 'abort' }));
    await run;
    expect(slot(slotId).stopping).toBe(true);
    expect(texts(slotId).map(([, text]) => text)).not.toContain(CHAT_STREAM_ERROR_MESSAGES.interrupted);

    await vi.advanceTimersByTimeAsync(5_000);

    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(s.stopping).toBe(false);
    expect(texts(slotId)).toEqual([
      ['user', Q],
      ['assistant', 'Revenue was'],
    ]);
    expect(s.messages[1].metadata?.custom?.status).toBe('stopped');
  });

  it('keeps the partial regenerated answer as a stopped reply', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    const close = openBody(frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new partial' }));
    const run = streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('new partial'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);

    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(s.regenerateMessageId).toBeNull();
    expect(texts(slotId)[1]).toEqual(['assistant', 'new partial']);
    expect(s.messages[1].metadata?.custom?.status).toBe('stopped');
  });
});

describe('events from a run that is no longer current', () => {
  it('cannot write into the slot after a newer run starts', async () => {
    const slotId = newSlot();
    let releaseFirst!: () => void;
    const firstGate = new Promise<void>((r) => (releaseFirst = r));
    fetchMock.mockImplementationOnce(async () => {
      await firstGate;
      return sseResponse([
        frame('TEXT_MESSAGE_START'),
        frame('TEXT_MESSAGE_CONTENT', { delta: 'STALE' }),
        frame('RUN_FINISHED', { result: { conversation: finishedConversation('STALE') } }),
      ]);
    });
    const first = streamMessageForSlot(slotId, 'first', request());

    respondWith([frame('RUN_FINISHED', { result: { conversation: finishedConversation('fresh answer') } })]);
    await streamMessageForSlot(slotId, 'second', request());
    releaseFirst();
    await first;

    expect(texts(slotId)).toEqual([
      ['user', 'What was Q3 revenue?'],
      ['assistant', 'fresh answer'],
    ]);
    expect(slot(slotId).streamingContent).toBe('');
  });
});

describe('asking the user a question mid-run', () => {
  it('drops the partial answer and parks the question on the placeholder row', async () => {
    const slotId = newSlot();
    respondWith({
      chunks: [
        frame('TEXT_MESSAGE_START'),
        frame('TEXT_MESSAGE_CONTENT', { delta: 'Let me check' }),
        frame('CUSTOM', {
          name: 'ask_user_question',
          value: { toolData: { name: 'ask_user_question', questions: [{ question: 'Which region?', options: ['EU', 'US'] }] } },
        }),
        frame('TEXT_MESSAGE_CONTENT', { delta: ' ignored' }),
      ],
      hang: true,
    });
    const run = streamMessageForSlot(slotId, Q, request());
    await vi.waitFor(() => expect(slot(slotId).pendingAskUserQuestion).toBeTruthy());

    const s = slot(slotId);
    const placeholderId = s.messages[s.messages.length - 1].id;
    expect(s.pendingAskUserQuestion).toMatchObject({ assistantMessageId: placeholderId, status: 'pending' });
    expect(s.streamingContent).toBe('');

    slot(slotId).abortController?.abort();
    await run;
  });

  it('keeps the answer when a card event has no questions (a refused call)', async () => {
    const slotId = newSlot();
    respondWith({
      chunks: [
        frame('TEXT_MESSAGE_START'),
        frame('TEXT_MESSAGE_CONTENT', { delta: 'Atlas ships on 15 December' }),
        frame('CUSTOM', {
          name: 'ask_user_question',
          value: { status: 'error', toolData: 'ask_user_question was not shown: give at least 2 options.' },
        }),
        frame('TEXT_MESSAGE_CONTENT', { delta: ' 2026.' }),
      ],
      hang: true,
    });
    const run = streamMessageForSlot(slotId, Q, request());
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Atlas ships on 15 December 2026.'));

    expect(slot(slotId).pendingAskUserQuestion).toBeFalsy();

    slot(slotId).abortController?.abort();
    await run;
  });

  it('keeps the question card and says so when the resume stream fails', async () => {
    const payload = {
      name: 'ask_user_question',
      questions: [{ question: 'Which region?', options: ['EU', 'US'] }],
    };
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', {
        name: 'ask_user_question',
        value: { toolData: payload },
      }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: payload }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, Q, request());
    expect(slot(slotId).pendingAskUserQuestion?.status).toBe('pending');

    const answers = {
      q1: { questionUuid: 'q1', selectedOptionIds: ['eu'], userInputs: {} },
    };
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers,
        status: 'submitted',
      },
    });

    respondWith([frame('RUN_ERROR', { message: 'offline' })]);
    await streamMessageForSlot(
      slotId,
      'User selections:\n1. "Which region?" → EU',
      request({ query: 'User selections:\n1. "Which region?" → EU' }),
      { resumeAskUserQuestion: true },
    );

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({
      status: 'pending',
      answers,
    });
    // The card row's text is hidden while the card is pending, so the toast is
    // the only place the user learns the answers never reached the model.
    expect(
      useToastStore.getState().toasts.map((t) => ({ variant: t.variant, description: t.description })),
    ).toEqual([{ variant: 'error', description: 'offline' }]);
  });

  it('keeps the first ask pending and does not mark it submitted', async () => {
    const payload = {
      name: 'ask_user_question',
      questions: [{ uuid: 'q-region', question: 'Which region?', options: [{ id: 'eu', label: 'EU' }] }],
    };
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', {
        name: 'ask_user_question',
        value: { toolData: payload },
      }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: payload }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, Q, request());

    expect(slot(slotId).pendingAskUserQuestion?.status).toBe('pending');
    expect(texts(slotId)).toEqual([
      ['user', Q],
      ['assistant', ''],
    ]);
  });

  it('happy-path resume keeps the follow-up on the same card', async () => {
    const payload = {
      name: 'ask_user_question',
      questions: [{
        uuid: 'q-region',
        question: 'Which region?',
        multiSelect: false,
        options: [
          { id: 'eu', label: 'EU', isUserInput: false },
          { id: 'us', label: 'US', isUserInput: false },
        ],
      }],
    };
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', {
        name: 'ask_user_question',
        value: { toolData: payload },
      }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: payload }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, Q, request());
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers: { 'q-region': { questionUuid: 'q-region', selectedOptionIds: ['eu'], userInputs: {} } },
        status: 'submitted',
      },
    });

    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'EU it is.' }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation('EU it is.'),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: payload }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
              storedMessage({
                _id: 'sel',
                messageType: 'user_query',
                content: 'User selections:\n1. "Which region?" → EU',
              }),
              storedMessage({ _id: 'a2', messageType: 'bot_response', content: 'EU it is.' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(
      slotId,
      'User selections:\n1. "Which region?" → EU',
      request({ query: 'User selections:\n1. "Which region?" → EU' }),
      { resumeAskUserQuestion: true },
    );

    expect(slot(slotId).pendingAskUserQuestion?.status).toBe('submitted');
    expect(texts(slotId)).toEqual([
      ['user', Q],
      ['assistant', 'EU it is.'],
    ]);
  });

  it('resume keeps live follow-up text when saved history is empty', async () => {
    const payload = {
      name: 'ask_user_question',
      questions: [{ uuid: 'q-region', question: 'Which region?', options: [{ id: 'eu', label: 'EU' }] }],
    };
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', {
        name: 'ask_user_question',
        value: { toolData: payload },
      }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: payload }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, Q, request());
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers: { 'q-region': { questionUuid: 'q-region', selectedOptionIds: ['eu'], userInputs: {} } },
        status: 'submitted',
      },
    });

    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Live follow-up stays.' }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: payload }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
              storedMessage({
                _id: 'sel',
                messageType: 'user_query',
                content: 'User selections:\n1. "Which region?" → EU',
              }),
              storedMessage({ _id: 'a2', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(
      slotId,
      'User selections:\n1. "Which region?" → EU',
      request({ query: 'User selections:\n1. "Which region?" → EU' }),
      { resumeAskUserQuestion: true },
    );

    expect(slot(slotId).pendingAskUserQuestion?.status).toBe('submitted');
    expect(texts(slotId)).toEqual([
      ['user', Q],
      ['assistant', 'Live follow-up stays.'],
    ]);
  });

  it('opens the question the resume ends on as a card of its own', async () => {
    const first = {
      name: 'ask_user_question',
      questions: [{
        uuid: 'q-proceed',
        question: 'How would you like to proceed?',
        multiSelect: false,
        options: [{ id: 'kb', label: 'Search the knowledge base instead', isUserInput: false }],
      }],
    };
    const second = {
      name: 'ask_user_question',
      questions: [{
        uuid: 'q-topic',
        question: 'What topic should I search for?',
        multiSelect: false,
        options: [{ id: 'keywords', label: 'Enter a topic or keywords', isUserInput: false }],
      }],
    };
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', { name: 'ask_user_question', value: { toolData: first } }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: first }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, Q, request());
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers: { 'q-proceed': { questionUuid: 'q-proceed', selectedOptionIds: ['kb'], userInputs: {} } },
        status: 'submitted',
      },
    });

    const resumeQuery = 'User selections:\n1. "How would you like to proceed?" → Search the knowledge base instead';
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: "I'll use the knowledge base." }),
      frame('CUSTOM', { name: 'ask_user_question', value: { toolData: second } }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation("I'll use the knowledge base."),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: first }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
              storedMessage({ _id: 'sel', messageType: 'user_query', content: resumeQuery }),
              storedMessage({
                _id: 'a2',
                messageType: 'bot_response',
                content: "I'll use the knowledge base.",
              }),
              storedMessage({
                _id: 't2',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: second }],
              }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(
      slotId,
      resumeQuery,
      request({ query: resumeQuery }),
      { resumeAskUserQuestion: true },
    );

    const pending = slot(slotId).pendingAskUserQuestion;
    expect(pending?.status).toBe('pending');
    expect(pending?.payload.questions.map((q) => q.uuid)).toEqual(['q-topic']);
    expect(pending?.answers).toEqual({});

    // Answer the question that resume asked, and have that second resume come
    // back with nothing. The text the first resume left on the card must not
    // pass for this one's answer, or the card locks with no way to retry.
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers: {
          'q-proceed': { questionUuid: 'q-proceed', selectedOptionIds: ['kb'], userInputs: {} },
          'q-topic': { questionUuid: 'q-topic', selectedOptionIds: ['keywords'], userInputs: {} },
        },
        status: 'submitted',
      },
    });
    const secondResumeQuery = 'User selections:\n1. "What topic should I search for?" → Enter a topic or keywords';
    respondWith([
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              storedMessage({
                _id: 't1',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: first }],
              }),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
              storedMessage({ _id: 'sel', messageType: 'user_query', content: resumeQuery }),
              storedMessage({
                _id: 'a2',
                messageType: 'bot_response',
                content: "I'll use the knowledge base.",
              }),
              storedMessage({
                _id: 't2',
                messageType: 'tool_call',
                tools: [{ toolName: 'ask_user_question', toolResult: second }],
              }),
              storedMessage({ _id: 'sel2', messageType: 'user_query', content: secondResumeQuery }),
              storedMessage({ _id: 'a3', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(
      slotId,
      secondResumeQuery,
      request({ query: secondResumeQuery }),
      { resumeAskUserQuestion: true },
    );

    expect(slot(slotId).pendingAskUserQuestion?.status).toBe('pending');
  });
});

describe('an agent that re-asks a question the user already answered', () => {
  const fiscalYear = {
    name: 'ask_user_question',
    questions: [{
      uuid: 'q-fy',
      question: 'Which fiscal year should I use?',
      multiSelect: false,
      options: [
        { id: 'fy24', label: 'FY2024', isUserInput: false },
        { id: 'latest', label: 'Most recent matching pair', isUserInput: false },
      ],
    }],
  };
  const picked = 'User selections:\n1. "Which fiscal year should I use?" → Most recent matching pair';
  const asked = (id: string) => storedMessage({
    _id: id,
    messageType: 'tool_call',
    tools: [{ toolName: 'ask_user_question', toolResult: fiscalYear }],
  });

  async function askThenAnswer(): Promise<string> {
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', { name: 'ask_user_question', value: { toolData: fiscalYear } }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              asked('t1'),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, Q, request());
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers: { 'q-fy': { questionUuid: 'q-fy', selectedOptionIds: ['latest'], userInputs: {} } },
        status: 'submitted',
      },
    });
    return slotId;
  }

  it('leaves the answered card closed when the resume asks the same question again', async () => {
    const slotId = await askThenAnswer();
    respondWith([
      frame('CUSTOM', { name: 'ask_user_question', value: { toolData: fiscalYear } }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation(''),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              asked('t1'),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
              storedMessage({ _id: 'sel', messageType: 'user_query', content: picked }),
              asked('t2'),
              storedMessage({ _id: 'a2', messageType: 'bot_response', content: '' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, picked, request({ query: picked }), { resumeAskUserQuestion: true });

    const pending = slot(slotId).pendingAskUserQuestion;
    expect(pending?.status).toBe('submitted');
    expect(pending?.payload.questions).toHaveLength(1);
    expect(slot(slotId).messages.map((m) => m.role)).toEqual(['user', 'assistant']);
  });

  it('closes the card once the agent answers instead', async () => {
    const slotId = await askThenAnswer();
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Here is the comparison.' }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation('Here is the comparison.'),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              asked('t1'),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
              storedMessage({ _id: 'sel', messageType: 'user_query', content: picked }),
              storedMessage({ _id: 'a2', messageType: 'bot_response', content: 'Here is the comparison.' }),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, picked, request({ query: picked }), { resumeAskUserQuestion: true });

    expect(slot(slotId).pendingAskUserQuestion?.status).toBe('submitted');
  });

  it('QAFIX-1: the approvals the answer run decided stay as receipts when it ends, not only after a reload', async () => {
    const slotId = await askThenAnswer();
    const approval = (interactionId: string, seq: number) => ({
      type: 'approval', interactionId, runId: 'run-2', toolCallId: `call-${interactionId}`,
      toolName: 'e2esaas__create_ticket', status: 'approved', seq,
    });
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Both tickets filed.' }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation('Both tickets filed.'),
            messages: [
              storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
              asked('t1'),
              storedMessage({ _id: 'a1', messageType: 'bot_response', content: '' }),
              storedMessage({ _id: 'sel', messageType: 'user_query', content: picked }),
              storedMessage({
                _id: 'a2', messageType: 'bot_response', content: 'Both tickets filed.',
                parts: [approval('ix.approve.t1.0', 3), approval('ix.approve.t2.0', 7), { type: 'text', content: 'Both tickets filed.' }],
              } as Partial<ConversationMessage>),
            ],
          },
        },
      }),
    ]);
    await streamMessageForSlot(slotId, picked, request({ query: picked }), { resumeAskUserQuestion: true });

    const parts = slot(slotId).messages.at(-1)?.metadata?.custom?.persistedParts as MessagePart[];
    expect(parts.filter((p) => p.type === 'approval').map((p) => [p.runId, p.interactionId, p.status])).toEqual([
      ['run-2', 'ix.approve.t1.0', 'approved'],
      ['run-2', 'ix.approve.t2.0', 'approved'],
    ]);
    expect(parts.some((p) => p.type === 'text' && p.content === 'Both tickets filed.')).toBe(true);
  });
});

describe('answering an approval card', () => {
  const WAITING = 'Waiting for your approval to run create_issue on Jira.';
  const CARD = { approvalId: 'ap-1', serverName: 'Jira', toolName: 'create_issue', expiresAt: 1_900_000_000_000 };
  const parked = (): ConversationMessage[] => [
    storedMessage({ _id: 'q1', messageType: 'user_query', content: Q }),
    storedMessage({
      _id: 'a1', messageType: 'bot_response', content: WAITING,
      parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'mcp_jira_create_issue', status: 'awaiting_approval', approval: CARD }],
    } as Partial<ConversationMessage>),
  ];

  async function stoppedOnTheCard(): Promise<string> {
    const slotId = newSlot();
    respondWith([frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation(WAITING), messages: parked() } } })]);
    await streamMessageForSlot(slotId, Q, request());
    return slotId;
  }

  const answer = (decision: 'allow' | 'deny') =>
    request({ query: `Tool approval: ${decision}`, toolApproval: { approvalId: 'ap-1', decision } });

  it('carries on the same reply: no new bubble, and the call is settled where the card was', async () => {
    const slotId = await stoppedOnTheCard();
    let liveParts: MessagePart[] = [];
    const unsubscribe = useChatStore.subscribe((state) => {
      const parts = state.slots[slotId]?.streamingParts;
      if (parts?.some((p) => p.toolCallId === 'c1' && p.approvalAnswer === 'allowed')) liveParts = parts;
    });
    respondWith([
      frame('TOOL_CALL_START', { toolCallId: 'c1', toolCallName: 'mcp_jira_create_issue', approved: true, approvalAnswer: 'allowed' }),
      frame('TOOL_CALL_END', { toolCallId: 'c1' }),
      frame('TOOL_CALL_RESULT', { toolCallId: 'c1', content: 'created JIRA-7', status: 'completed' }),
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Filed JIRA-7.' }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation('Filed JIRA-7.'),
            messages: [
              ...parked(),
              storedMessage({ _id: 'ans', messageType: 'user_query', content: 'Tool approval: allow' }),
              storedMessage({
                _id: 'a2', messageType: 'bot_response', content: 'Filed JIRA-7.',
                parts: [{ type: 'tool_call', toolCallId: 'c1', toolName: 'mcp_jira_create_issue', status: 'completed', approved: true, approvalAnswer: 'allowed' }],
              } as Partial<ConversationMessage>),
            ],
          },
        },
      }),
    ]);

    const streaming = streamMessageForSlot(slotId, 'Tool approval: allow', answer('allow'), { reuseRowId: 'a1' });
    expect(texts(slotId)).toEqual([['user', Q], ['assistant', WAITING]]);
    expect(slot(slotId).streamingQuestion).toBe(Q);
    await streaming;
    unsubscribe();

    // The card's call is replaced where it was, not added again below it.
    expect(liveParts.filter((p) => p.toolCallId === 'c1')).toEqual([
      expect.objectContaining({ approved: true, approvalAnswer: 'allowed', approval: CARD }),
    ]);
    expect(texts(slotId)).toEqual([['user', Q], ['assistant', 'Filed JIRA-7.']]);
    expect(slot(slotId).messages[1].id).toBe('a1');
    expect(JSON.parse(String(fetchMock.mock.calls.at(-1)?.[1]?.body)).toolApproval).toEqual({ approvalId: 'ap-1', decision: 'allow' });
  });

  it("never writes over another turn's reply when this tab no longer has the card's row", async () => {
    const slotId = await stoppedOnTheCard();
    const other = [
      { id: 'q2', role: 'user' as const, content: [{ type: 'text' as const, text: 'Something else' }] },
      { id: 'a9', role: 'assistant' as const, content: [{ type: 'text' as const, text: 'Another answer.' }] },
    ];
    useChatStore.getState().updateSlot(slotId, { messages: [slot(slotId).messages[0], ...other] });
    respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Filed JIRA-7.' }), frame('RUN_FINISHED', { result: { conversation: finishedConversation('Filed JIRA-7.') } })]);
    const streaming = streamMessageForSlot(slotId, 'Tool approval: allow', answer('allow'), { reuseRowId: 'gone' });
    // A row of its own, under no bubble: the answer to a card is none.
    expect(texts(slotId).slice(0, 3)).toEqual([['user', Q], ['user', 'Something else'], ['assistant', 'Another answer.']]);
    expect(slot(slotId).messages).toHaveLength(4);
    expect(slot(slotId).messages[3].role).toBe('assistant');
    await streaming;
  });

  it("carries on its own reply when someone else's turn came after it", async () => {
    const slotId = await stoppedOnTheCard();
    const other = [
      { id: 'q2', role: 'user' as const, content: [{ type: 'text' as const, text: 'Something else' }] },
      { id: 'a9', role: 'assistant' as const, content: [{ type: 'text' as const, text: 'Another answer.' }] },
    ];
    useChatStore.getState().updateSlot(slotId, { messages: [...slot(slotId).messages, ...other] });
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Filed JIRA-7.' }),
      frame('RUN_FINISHED', {
        result: {
          conversation: {
            ...finishedConversation('Filed JIRA-7.'),
            messages: [...parked(), storedMessage({ _id: 'ans', messageType: 'user_query', content: 'Tool approval: allow' }), storedMessage({ _id: 'a2', messageType: 'bot_response', content: 'Filed JIRA-7.' })],
          },
        },
      }),
    ]);
    const streaming = streamMessageForSlot(slotId, 'Tool approval: allow', answer('allow'), { reuseRowId: 'a1' });
    expect(texts(slotId)).toEqual([['user', Q], ['assistant', WAITING], ['user', 'Something else'], ['assistant', 'Another answer.']]);
    expect(slot(slotId).streamingQuestion).toBe(Q);
    await streaming;
    expect(texts(slotId)[1]).toEqual(['assistant', 'Filed JIRA-7.']);
  });

  it('leaves the card as it was and says so when the answer fails to send', async () => {
    const slotId = await stoppedOnTheCard();
    const before = slot(slotId).messages;
    respondWith([frame('RUN_ERROR', { message: 'offline' })]);

    await streamMessageForSlot(slotId, 'Tool approval: deny', answer('deny'), { reuseRowId: 'a1' });

    expect(slot(slotId).messages).toEqual(before);
    expect(slot(slotId).isStreaming).toBe(false);
    expect(
      useToastStore.getState().toasts.map((t) => ({ variant: t.variant, title: t.title, description: t.description })),
    ).toEqual([{ variant: 'error', title: "Couldn't send your answer. Try again.", description: 'offline' }]);
  });
});

describe('regenerating an answer', () => {
  it('keeps the trail drawn while the saved answer loads, so it folds in place instead of being drawn again', async () => {
    // Every flush is due at once, as when the last read comes a moment after the one before it.
    let clock = Date.now();
    vi.spyOn(Date, 'now').mockImplementation(() => (clock += 50));
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    // The last text and the run's end arrive in one read, as they often do over the network.
    respondWith([
      frame('TEXT_MESSAGE_START', { messageId: 'm1' }) + frame('TEXT_MESSAGE_CONTENT', { delta: 'I will search.' }),
      frame('TEXT_MESSAGE_CONTENT', { delta: ' New answer.' }) + frame('RUN_FINISHED', { result: {} }),
    ]);
    let loaded!: (value: unknown) => void;
    vi.spyOn(apiClient, 'get').mockReturnValueOnce(new Promise((resolve) => { loaded = resolve; }) as never);
    const emptiedWhileLive: number[] = [];
    let hadParts = false;
    const stop = useChatStore.subscribe((state) => {
      const s = state.slots[slotId];
      if (!s?.isStreaming) return;
      if ((s.streamingParts ?? []).length > 0) hadParts = true;
      else if (hadParts) emptiedWhileLive.push(s.streamingContent.length);
    });

    const run = streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });
    await vi.waitFor(() => expect(loaded).toBeTypeOf('function'));
    // The reload is still on its way: the run is on screen with its trail.
    await new Promise((r) => setTimeout(r, 0));
    expect(slot(slotId).isStreaming).toBe(true);
    expect(hadParts).toBe(true);
    expect(emptiedWhileLive).toEqual([]);

    loaded({ data: { conversation: { ...finishedConversation('New answer.'), id: 'conv-1' } } });
    await run;
    await vi.waitFor(() => expect(slot(slotId).isStreaming).toBe(false));
    stop();
    expect(emptiedWhileLive).toEqual([]);
  });

  it('reloads the conversation when the new answer is saved', async () => {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new' }), frame('RUN_FINISHED', { result: {} })]);
    const get = vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: { ...finishedConversation('new answer'), id: 'conv-1' } },
    });

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    expect(fetchMock.mock.calls[0][0]).toBe('/api/v1/conversations/conv-1/message/a1/regenerate?frame=turn');
    expect(get.mock.calls[0][0]).toBe('/api/v1/conversations/conv-1/');
    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(s.regenerateMessageId).toBeNull();
    expect(texts(slotId)[1]).toEqual(['assistant', 'new answer']);
  });

  it('does not turn the question card the reply followed into an open one again', async () => {
    const slotId = newSlot('conv-1');
    const card = {
      name: 'ask_user_question' as const,
      questions: [{ uuid: 'q1', question: 'Which ticket?', multiSelect: false, options: [{ id: 'a', label: 'PP-409', isUserInput: false }] }],
    };
    const answers = { q1: { questionUuid: 'q1', selectedOptionIds: ['a'], userInputs: {} } };
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
      pendingAskUserQuestion: { assistantMessageId: 'a1', payload: card, answers, sentAnswers: answers, status: 'persisted' },
    });
    respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new' }), frame('RUN_FINISHED', { result: {} })]);
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: { ...finishedConversation('new answer'), id: 'conv-1' } },
    });

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    // An open card would take the next click as a new answer and add a message after the reply.
    expect(slot(slotId).pendingAskUserQuestion).toBeFalsy();
  });

  it('keeps a question card that is still waiting for its answer', async () => {
    const slotId = newSlot('conv-1');
    const card = {
      name: 'ask_user_question' as const,
      questions: [{ uuid: 'q1', question: 'Which ticket?', multiSelect: false, options: [{ id: 'a', label: 'PP-409', isUserInput: false }] }],
    };
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
      pendingAskUserQuestion: { assistantMessageId: 'a1', payload: card, answers: {}, status: 'pending' },
    });
    respondWith(jsonResponse(500, {}));

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ assistantMessageId: 'a1', status: 'pending' });
  });

  it('shows the degraded-search note on a regenerated answer', async () => {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new' }), frame('RUN_FINISHED', { result: { meta: { searchDegraded: true } } })]);
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: { ...finishedConversation('new answer'), id: 'conv-1' } },
    });

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    expect(degradedRows(slotId)).toEqual(['a1']);
  });

  it('keeps the degraded-search note of the old answer when the regenerate request fails', async () => {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }], metadata: { custom: { searchDegraded: true } } },
      ],
    });
    respondWith(jsonResponse(500, {}));

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    expect(degradedRows(slotId)).toEqual(['a1']);
  });

  it('keeps the degraded-search note of the old answer when reloading the regenerated one fails', async () => {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }], metadata: { custom: { searchDegraded: true } } },
      ],
    });
    respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new' }), frame('RUN_FINISHED', { result: { meta: {} } })]);
    vi.spyOn(apiClient, 'get').mockRejectedValueOnce(new Error('reload failed'));

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    expect(degradedRows(slotId)).toEqual(['a1']);
  });

  describe('the note stays with its answer on every way a regenerate can end', () => {
    const cardCustom = {
      searchDegraded: true,
      persistedAskUserQuestion: { name: 'ask_user_question', questions: [{ question: 'Which region?', options: [{ label: 'EU' }] }] },
      persistedAskUserQuestionAnswers: { q1: { questionUuid: 'q1', selectedOptionIds: ['o1'], userInputs: {} } },
    };
    const answeredCardSlot = () => {
      const slotId = newSlot('conv-1');
      useChatStore.getState().updateSlot(slotId, {
        messages: [
          { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
          { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }], metadata: { custom: cardCustom } },
        ],
      });
      return slotId;
    };
    const failingBody = () => {
      const encoder = new TextEncoder();
      fetchMock.mockResolvedValueOnce(new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          controller.enqueue(encoder.encode(frame('TEXT_MESSAGE_START')));
          controller.error(new Error('connection lost'));
        },
      }), { status: 200 }));
    };

    it('an edited question whose request is refused keeps the old answer and its note', async () => {
      const slotId = degradedSlot();
      respondWith(jsonResponse(500, {}));
      await streamRegenerateForSlot(slotId, 'a1', regenOptions, undefined, { query: 'Q2' });
      expect(degradedRows(slotId)).toEqual(['a1']);
    });

    it('an edited question whose stream drops mid-way keeps the old answer\'s note while the server runs it, and after it has nothing of it', async () => {
      vi.useFakeTimers();
      const slotId = degradedSlot();
      failingBody();
      const get = vi.spyOn(apiClient, 'get').mockResolvedValue({ data: { conversation: { ...finishedConversation('old answer'), id: 'conv-1', status: 'Inprogress' } } });
      const run = streamRegenerateForSlot(slotId, 'a1', regenOptions, undefined, { query: 'Q2' });
      await vi.advanceTimersByTimeAsync(4_000);
      expect(slot(slotId)).toMatchObject({ isStreaming: true, regenerateMessageId: 'a1' });
      expect(degradedRows(slotId)).toEqual(['a1']);
      get.mockRejectedValue({ type: ErrorType.NOT_FOUND, message: 'Not found', statusCode: 404 });
      await vi.advanceTimersByTimeAsync(3_000);
      await run;
      vi.useRealTimers();
      expect(texts(slotId)[1]).toEqual(['assistant', 'old answer']);
      expect(degradedRows(slotId)).toEqual(['a1']);
      expect(slot(slotId).isStreaming).toBe(false);
    });

    it('an edited question whose request fails outright, and of which the server has nothing, keeps the old answer\'s note', async () => {
      const slotId = degradedSlot();
      fetchMock.mockRejectedValueOnce(new Error('network down'));
      vi.spyOn(apiClient, 'get').mockRejectedValue({ type: ErrorType.NOT_FOUND, message: 'Not found', statusCode: 404 });
      await streamRegenerateForSlot(slotId, 'a1', regenOptions, undefined, { query: 'Q2' });
      expect(texts(slotId)[1]).toEqual(['assistant', 'old answer']);
      expect(degradedRows(slotId)).toEqual(['a1']);
      expect(slot(slotId).isStreaming).toBe(false);
    });

    it('an answered question card regenerated and refused keeps the answer\'s note', async () => {
      const slotId = answeredCardSlot();
      respondWith(jsonResponse(500, {}));
      await streamRegenerateForSlot(slotId, 'a1', regenOptions);
      expect(degradedRows(slotId)).toEqual(['a1']);
    });

    it('an answered question card whose regenerate stream drops keeps the answer\'s note (the card goes, the note stays)', async () => {
      const slotId = answeredCardSlot();
      failingBody();
      vi.spyOn(apiClient, 'get').mockRejectedValue({ type: ErrorType.NOT_FOUND, message: 'Not found', statusCode: 404 });
      await streamRegenerateForSlot(slotId, 'a1', regenOptions);
      expect(degradedRows(slotId)).toEqual(['a1']);
    });

    it('a regenerated answer without a partial search does not inherit the old answer\'s note', async () => {
      const slotId = degradedSlot();
      respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new' }), frame('RUN_FINISHED', { result: { meta: {} } })]);
      vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
        data: { conversation: { ...finishedConversation('new answer'), id: 'conv-1' } },
      });
      await streamRegenerateForSlot(slotId, 'a1', regenOptions);
      expect(degradedRows(slotId)).toEqual([]);
    });
  });

  it('leaves the previous answer in place when the regenerate request fails', async () => {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    respondWith(jsonResponse(500, {}));
    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });
    const s = slot(slotId);
    expect(s.isStreaming).toBe(false);
    expect(s.regenerateMessageId).toBeNull();
    expect(texts(slotId)[1]).toEqual(['assistant', 'old answer']);
  });
});

describe('loading older messages', () => {
  it('prepends only messages the thread does not already have', async () => {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [{ id: 'q2', role: 'user', content: [{ type: 'text', text: 'newer' }] }],
      messagePagination: { currentPage: 1, hasOlderMessages: true, isLoadingOlder: false },
    });
    const get = vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: {
        conversation: {
          messages: [storedMessage({ _id: 'q1', content: 'older' }), storedMessage({ _id: 'q2', content: 'newer' })],
          pagination: { page: 2, limit: 20, totalCount: 3, totalPages: 2, hasNextPage: false, hasPrevPage: true },
        },
      },
    });

    await loadOlderMessagesForSlot(slotId);

    expect(get.mock.calls[0][1]).toMatchObject({ params: { page: 2 } });
    expect(slot(slotId).messages.map((m) => m.id)).toEqual(['q1', 'q2']);
    expect(slot(slotId).messagePagination).toEqual({ currentPage: 2, hasOlderMessages: false, isLoadingOlder: false });
  });

  describe('from a chat of 250 messages on the server', () => {
    /** The server: pages counted from the newest message, however many there are by now. */
    function serve(count: () => number) {
      return vi.spyOn(apiClient, 'get').mockImplementation(async (_url, config) => {
        const { page, limit = 20 } = config!.params as { page: number; limit?: number };
        const end = Math.max(0, count() - (page - 1) * limit);
        const messages = Array.from({ length: end }, (_, i) => storedMessage({ _id: `m${i + 1}`, content: `row ${i + 1}` })).slice(Math.max(0, end - limit));
        return { data: { conversation: { messages, pagination: { page, limit, totalCount: count(), totalPages: 0, hasNextPage: end > limit, hasPrevPage: page > 1 } } } } as never;
      });
    }
    /** The messages from `from` to `to` are loaded, `pages` pages of 20 so far. */
    function openWith(from: number, to: number, pages: number): string {
      const slotId = newSlot('conv-1');
      useChatStore.getState().updateSlot(slotId, {
        messages: Array.from({ length: to - from + 1 }, (_, i) => ({ id: `m${from + i}`, role: 'user' as const, content: [{ type: 'text' as const, text: `row ${from + i}` }] })),
        messagePagination: { currentPage: pages, hasOlderMessages: true, isLoadingOlder: false },
      });
      return slotId;
    }
    const oldest = (id: string) => slot(id).messages[0].id;
    const whole = (id: string, from: number) => expect(slot(id).messages.map((m) => m.id)).toEqual(Array.from({ length: slot(id).messages.length }, (_, i) => `m${from + i}`));

    it.each([
      [1, 231, 151, 5],
      [7, 111, 51, 10],
    ])('a jump asks for a hundred at a time (%i pages loaded), and scrolling goes on from there', async (pages, from, reached, pagesThen) => {
      const get = serve(() => 250);
      const slotId = openWith(from, 250, pages);

      await loadOlderMessagesForSlot(slotId, { atOnce: true, size: 100 });

      expect(get.mock.calls[0][1]).toMatchObject({ params: { limit: 100 } });
      expect(oldest(slotId)).toBe(`m${reached}`);
      expect(slot(slotId).messagePagination).toEqual({ currentPage: pagesThen, hasOlderMessages: true, isLoadingOlder: false });

      await loadOlderMessagesForSlot(slotId);

      expect(oldest(slotId)).toBe(`m${reached - 20}`);
      whole(slotId, reached - 20);
    });

    it('older messages can still be reached after more than a page of new ones came live', async () => {
      serve(() => 295);
      const slotId = openWith(231, 295, 1);

      for (let i = 0; i < 4; i += 1) await loadOlderMessagesForSlot(slotId);

      expect(oldest(slotId)).toBe('m196');
      whole(slotId, 196);
    });
  });

  /** A chat with its newest question, and the page of 20 before it on the server. */
  function openWithPage(letters = 0, kinds: ConversationMessage['messageType'][] = ['user_query']): string {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [{ id: 'm21', role: 'user', content: [{ type: 'text', text: 'newest' }] }],
      messagePagination: { currentPage: 1, hasOlderMessages: true, isLoadingOlder: false },
    });
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: {
        conversation: {
          messages: Array.from({ length: 20 }, (_, i) => storedMessage({ _id: `m${i + 1}`, messageType: kinds[i % kinds.length], content: `row ${i + 1}`.padEnd(letters, '.') })),
          pagination: { page: 2, limit: 20, totalCount: 21, totalPages: 2, hasNextPage: false, hasPrevPage: true },
        },
      },
    });
    return slotId;
  }
  const page = Array.from({ length: 21 }, (_, i) => `m${i + 1}`);

  /** What is on the page of the chat, as each change of the store leaves it, while `run` goes on. */
  async function drawnDuring(slotId: string, run: () => Promise<void>) {
    const seen: { ids: string[]; top: string; loading?: boolean; page?: number }[] = [];
    const stop = useChatStore.subscribe((s) => {
      const { messages, drawnFrom, messagePagination: p } = s.slots[slotId];
      const rows = drawnRows(messages, drawnFrom);
      if (rows.length !== (seen.at(-1)?.ids.length ?? 1)) seen.push({ ids: rows.map((m) => m.id!), top: rows[0].role, loading: p?.isLoadingOlder, page: p?.currentPage });
    });
    await run();
    stop();
    return seen;
  }

  it('draws a page over a few frames, the nearest rows first, and is loading until the last', async () => {
    const slotId = openWithPage();
    const seen = await drawnDuring(slotId, () => loadOlderMessagesForSlot(slotId));
    expect(seen.map(({ ids, loading, page: at }) => ({ from: ids[0], rows: ids.length, loading, page: at }))).toEqual([
      { from: 'm13', rows: 9, loading: true, page: 1 },
      { from: 'm5', rows: 17, loading: true, page: 1 },
      { from: 'm1', rows: 21, loading: false, page: 2 },
    ]);
    expect(slot(slotId).messages.map((m) => m.id)).toEqual(page);
  });

  it.each([
    { letters: 3_000, perFrame: 3 },
    { letters: 40_000, perFrame: 1 },
  ])('draws fewer long rows at a time: $perFrame of $letters letters', async ({ letters, perFrame }) => {
    const slotId = openWithPage(letters);
    const rows = [1, ...(await drawnDuring(slotId, () => loadOlderMessagesForSlot(slotId))).map(({ ids }) => ids.length)];
    expect(rows.slice(1).map((n, i) => n - rows[i])).toEqual(Array.from({ length: Math.ceil(20 / perFrame) }, (_, i) => Math.min(perFrame, 20 - i * perFrame)));
  });

  it('draws two answers at a time, each with its question', async () => {
    const slotId = openWithPage(0, ['user_query', 'bot_response']);
    const seen = await drawnDuring(slotId, () => loadOlderMessagesForSlot(slotId));
    expect(seen.map(({ ids }) => ids.length)).toEqual([5, 9, 13, 17, 21]);
  });

  it('never draws an answer without its question', async () => {
    const slotId = openWithPage(20_000, ['user_query', 'bot_response']);
    const seen = await drawnDuring(slotId, () => loadOlderMessagesForSlot(slotId));
    expect(seen).toHaveLength(10);
    expect(new Set(seen.map(({ top }) => top))).toEqual(new Set(['user']));
  });

  it('draws it in one go for a jump', async () => {
    const slotId = openWithPage();
    const seen = await drawnDuring(slotId, () => loadOlderMessagesForSlot(slotId, { atOnce: true }));
    expect(seen.map(({ ids }) => ids.length)).toEqual([21]);
  });

  /** Runs `then` once the first rows of the page are drawn. */
  const onFirstStep = (slotId: string, then: () => void) => {
    const stop = useChatStore.subscribe((s) => {
      if (drawnRows(s.slots[slotId].messages, s.slots[slotId].drawnFrom).length !== 9) return;
      stop();
      then();
    });
  };
  const said = (id: string, text: string) => ({ id, role: 'user' as const, content: [{ type: 'text' as const, text }] });

  it('keeps what comes in meanwhile, and what is taken away stays away, drawn already or not', async () => {
    const slotId = openWithPage();
    onFirstStep(slotId, () => {
      const messages = slot(slotId).messages.filter((m) => m.id !== 'm2' && m.id !== 'm13');
      useChatStore.getState().updateSlot(slotId, { messages: [...messages, said('m22', 'just now')] });
    });
    await loadOlderMessagesForSlot(slotId);
    expect(slot(slotId).messages.map((m) => m.id)).toEqual([...page.filter((id) => id !== 'm2' && id !== 'm13'), 'm22']);
    expect(slot(slotId)).toMatchObject({ drawnFrom: undefined, messagePagination: { currentPage: 2, isLoadingOlder: false } });
  });

  it('leaves a chat that was read again meanwhile as that read made it', async () => {
    const slotId = openWithPage();
    const anew = { messages: [said('m21', 'newest')], messagePagination: { currentPage: 1, hasOlderMessages: true, isLoadingOlder: false } };
    onFirstStep(slotId, () => useChatStore.getState().updateSlot(slotId, anew));
    await loadOlderMessagesForSlot(slotId);
    expect(slot(slotId).messages.map((m) => m.id)).toEqual(['m21']);
    expect(slot(slotId)).toMatchObject({ drawnFrom: undefined, messagePagination: anew.messagePagination });
  });

  it('lets the next scroll try again after a failed load', async () => {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messagePagination: { currentPage: 1, hasOlderMessages: true, isLoadingOlder: false },
    });
    vi.spyOn(apiClient, 'get').mockRejectedValueOnce(new Error('offline'));
    await loadOlderMessagesForSlot(slotId);
    expect(slot(slotId).messagePagination).toEqual({ currentPage: 1, hasOlderMessages: true, isLoadingOlder: false });
  });
});

describe('answering, skipping and ignoring a card in a live chat', () => {
  const question = (uuid: string, text: string, labels: string[], multiSelect = false) => ({
    uuid,
    question: text,
    multiSelect,
    options: labels.map((label, i) => ({ id: `${uuid}-o${i}`, label, isUserInput: false })),
  });
  const region = question('q-region', 'Which region?', ['EU', 'US']);
  const format = question('q-format', 'Which format?', ['Table', 'Chart']);
  const card = (...questions: ReturnType<typeof question>[]) => ({ name: 'ask_user_question', questions });
  const saved = (id: string, payload: ReturnType<typeof card>) => storedMessage({
    _id: id,
    messageType: 'tool_call',
    tools: [{ toolName: 'ask_user_question', toolResult: payload }],
  });
  const said = (id: string, content: string) => storedMessage({ _id: id, messageType: 'user_query', content });
  const replied = (id: string, content = '') => storedMessage({ _id: id, messageType: 'bot_response', content });
  const finished = (answer: string, messages: ConversationMessage[]) =>
    frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation(answer), messages } } });
  const selections = (...lines: string[]) =>
    `User selections:\n${lines.map((l, i) => `${i + 1}. ${l}`).join('\n')}`;
  const pick = (uuid: string, ids: string[]) => ({ [uuid]: { questionUuid: uuid, selectedOptionIds: ids, userInputs: {} } });

  async function ask(payload: ReturnType<typeof card>, goal = Q): Promise<string> {
    const slotId = newSlot();
    respondWith([
      frame('CUSTOM', { name: 'ask_user_question', value: { toolData: payload } }),
      finished('', [said('u1', goal), saved('t1', payload), replied('b1')]),
    ]);
    await streamMessageForSlot(slotId, goal, request({ query: goal }));
    return slotId;
  }

  function submit(slotId: string, answers: Record<string, unknown>) {
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers: answers as never,
        status: 'submitted',
      },
    });
  }

  async function resume(slotId: string, query: string, reply: string, history: ConversationMessage[]) {
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: reply }),
      finished(reply, history),
    ]);
    await streamMessageForSlot(slotId, query, request({ query }), { resumeAskUserQuestion: true });
  }

  it('a card with two questions answered together ends closed with the reply on its row', async () => {
    const payload = card(region, format);
    const slotId = await ask(payload);
    const answers = { ...pick('q-region', ['q-region-o1']), ...pick('q-format', ['q-format-o1']) };
    submit(slotId, answers);
    const query = selections('"Which region?" → US', '"Which format?" → Chart');

    await resume(slotId, query, 'Here is the chart.', [
      said('u1', Q), saved('t1', payload), replied('b1'), said('sel', query), replied('b2', 'Here is the chart.'),
    ]);

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ status: 'submitted', answers });
    expect(texts(slotId)).toEqual([['user', Q], ['assistant', 'Here is the chart.']]);
  });

  it('skipping a card closes it and the reply still lands on its row', async () => {
    const payload = card(region);
    const slotId = await ask(payload);
    const answers = pick('q-region', ['__no_preference__']);
    submit(slotId, answers);
    const query = selections('"Which region?" → [No preference]');

    await resume(slotId, query, 'Going global.', [
      said('u1', Q), saved('t1', payload), replied('b1'), said('sel', query), replied('b2', 'Going global.'),
    ]);

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ status: 'submitted', answers });
    expect(texts(slotId)).toEqual([['user', Q], ['assistant', 'Going global.']]);
  });

  it('skipping one of two questions keeps the other answer on the closed card', async () => {
    const payload = card(region, format);
    const slotId = await ask(payload);
    const answers = { ...pick('q-region', ['__no_preference__']), ...pick('q-format', ['q-format-o0']) };
    submit(slotId, answers);
    const query = selections('"Which region?" → [No preference]', '"Which format?" → Table');

    await resume(slotId, query, 'Table, any region.', [
      said('u1', Q), saved('t1', payload), replied('b1'), said('sel', query), replied('b2', 'Table, any region.'),
    ]);

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ status: 'submitted', answers });
  });

  it('typing a message while the card is open answers it: the card closes on its own row', async () => {
    const payload = card(region);
    const slotId = await ask(payload, 'plan the launch');

    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Hi!' }),
      finished('Hi!', [
        said('u1', 'plan the launch'), saved('t1', payload), replied('b1'), said('u2', 'hello'), replied('b2', 'Hi!'),
      ]),
    ]);
    await streamMessageForSlot(slotId, 'hello', request({ query: 'hello' }));

    expect(texts(slotId)).toEqual([['user', 'plan the launch'], ['assistant', ''], ['user', 'hello'], ['assistant', 'Hi!']]);
    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
    expect(slot(slotId).messages[1].metadata?.custom?.persistedAskUserQuestion).toMatchObject({ repliedInChat: true });
  });

  it('stopping as the card appears, then chatting, closes the card with the chat on its own row', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-real/cancel': { status: 200, data: { cancelled: true } } });
    const payload = card(region);
    const slotId = newSlot('conv-real');
    let close!: (...lastFrames: string[]) => void;
    const encoder = new TextEncoder();
    fetchMock.mockResolvedValueOnce(new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(frame('CUSTOM', {
          name: 'ask_user_question',
          value: { toolData: payload },
        })));
        close = (...lastFrames) => {
          for (const f of lastFrames) controller.enqueue(encoder.encode(f));
          controller.close();
        };
      },
    }), { status: 200 }));

    const run = streamMessageForSlot(
      slotId,
      'helpme',
      request({ query: 'helpme', conversationId: 'conv-real' }),
    );
    await vi.waitFor(() => expect(slot(slotId).pendingAskUserQuestion?.status).toBe('pending'));
    const cardRowId = slot(slotId).pendingAskUserQuestion!.assistantMessageId;

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);
    vi.useRealTimers();

    expect(slot(slotId).isStreaming).toBe(false);
    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({
      status: 'pending',
      assistantMessageId: cardRowId,
    });

    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Hi!' }),
      finished('Hi!', [
        said('u1', 'helpme'), saved('t1', payload),
        storedMessage({ _id: 'b1', messageType: 'bot_response', content: '', status: 'stopped' }),
        said('u2', 'hiii'), replied('b2', 'Hi!'),
      ]),
    ]);
    await streamMessageForSlot(slotId, 'hiii', request({ query: 'hiii', conversationId: 'conv-real' }));

    expect(texts(slotId)).toEqual([
      ['user', 'helpme'], ['assistant', ''],
      ['user', 'hiii'], ['assistant', 'Hi!'],
    ]);
    expect(slot(slotId).messages[1].metadata?.custom?.persistedAskUserQuestion).toMatchObject({ repliedInChat: true });
    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
  });

  it('a typed reply does not write its reply onto the card it answered', async () => {
    const payload = card(region);
    const slotId = await ask(payload, 'ask me one question');
    const later = 'You asked me to: send an email saying Hello from Pipeshub.';
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: later }),
      finished(later, [
        said('u1', 'ask me one question'), saved('t1', payload), replied('b1'),
        said('u2', 'what are the things i asked u to do'), replied('b2', later),
      ]),
    ]);
    await streamMessageForSlot(
      slotId,
      'what are the things i asked u to do',
      request({ query: 'what are the things i asked u to do' }),
    );

    const cardRow = slot(slotId).messages[1];
    expect(getThreadMessagePlainText(cardRow)).toBe('');
    expect(texts(slotId)).toEqual([
      ['user', 'ask me one question'], ['assistant', ''],
      ['user', 'what are the things i asked u to do'], ['assistant', later],
    ]);
    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
  });

  it('the card closes the moment a typed reply is sent, before its answer arrives', async () => {
    const payload = card(region);
    const slotId = await ask(payload, 'plan the launch');
    const cardRowId = slot(slotId).pendingAskUserQuestion!.assistantMessageId;

    respondWith({
      chunks: [frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Planning for EU' })],
      hang: true,
    });
    const run = streamMessageForSlot(slotId, 'EU, please', request({ query: 'EU, please' }));
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Planning for EU'));

    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
    const cardRow = slot(slotId).messages.find((m) => m.id === cardRowId);
    expect(cardRow?.metadata?.custom?.persistedAskUserQuestion).toMatchObject({ repliedInChat: true });

    slot(slotId).abortController?.abort();
    await run;
  });

  it('a typed reply after an answer that got no reply keeps that answer on the closed card', async () => {
    const payload = card(region);
    const slotId = await ask(payload, 'ask me one question');
    const later = 'You asked me to: send an email saying Hello from Pipeshub.';
    const query = selections('"Which region?" → EU');
    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: later }),
      finished(later, [
        said('u1', 'ask me one question'), saved('t1', payload), replied('b1'),
        said('sel', query),
        said('u2', 'what are the things i asked u to do'), replied('b2', later),
      ]),
    ]);
    await streamMessageForSlot(
      slotId,
      'what are the things i asked u to do',
      request({ query: 'what are the things i asked u to do' }),
    );

    expect(getThreadMessagePlainText(slot(slotId).messages[1])).not.toContain('You asked me to');
    expect(texts(slotId)).toEqual([
      ['user', 'ask me one question'], ['assistant', ''],
      ['user', 'what are the things i asked u to do'], ['assistant', later],
    ]);
    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
    expect(slot(slotId).messages[1].metadata?.custom?.persistedAskUserQuestionAnswers).toMatchObject(
      pick('q-region', ['q-region-o0']),
    );
  });

  it('a typed reply streams on a turn of its own, not onto the card row', async () => {
    const payload = card(region);
    const slotId = await ask(payload, 'plan the launch');
    const cardRowId = slot(slotId).pendingAskUserQuestion!.assistantMessageId;

    respondWith({
      chunks: [frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Planning for EU' })],
      hang: true,
    });
    const run = streamMessageForSlot(slotId, 'EU, please', request({ query: 'EU, please' }));
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Planning for EU'));

    expect(slot(slotId).streamingQuestion).toBe('EU, please');
    expect(slot(slotId).messages.map((m) => m.role)).toEqual(['user', 'assistant', 'user', 'assistant']);
    expect(slot(slotId).messages[1].id).toBe(cardRowId);
    expect(slot(slotId).messages[3].id).not.toBe(cardRowId);

    slot(slotId).abortController?.abort();
    await run;
  });

  it('asks only the new question when the agent asks more, none of it sent yet', async () => {
    const slotId = await ask(card(region));
    const sent = pick('q-region', ['q-region-o0']);
    submit(slotId, sent);
    respondWith({
      chunks: [frame('CUSTOM', { name: 'ask_user_question', value: { toolData: card(format) } })],
      hang: true,
    });
    const query = selections('"Which region?" → EU');
    const run = streamMessageForSlot(slotId, query, request({ query }), { resumeAskUserQuestion: true });
    await vi.waitFor(() => expect(slot(slotId).pendingAskUserQuestion?.status).toBe('pending'));

    expect(slot(slotId).pendingAskUserQuestion?.payload.questions.map((q) => q.uuid)).toEqual(['q-format']);
    expect(slot(slotId).pendingAskUserQuestion?.answers).toEqual({});
    expect(slot(slotId).pendingAskUserQuestion?.sentAnswers).toBeUndefined();

    slot(slotId).abortController?.abort();
    await run;
  });

  it('does not mark answers as sent for a card that was never submitted', async () => {
    const slotId = await ask(card(region));

    expect(slot(slotId).pendingAskUserQuestion?.sentAnswers).toBeUndefined();
  });

  it('a second card in a later turn does not disturb the first answered card', async () => {
    const first = card(region);
    const slotId = await ask(first, 'plan the launch');
    submit(slotId, pick('q-region', ['q-region-o0']));
    const firstQuery = selections('"Which region?" → EU');
    await resume(slotId, firstQuery, 'Planning for EU.', [
      said('u1', 'plan the launch'), saved('t1', first), replied('b1'), said('s1', firstQuery), replied('b2', 'Planning for EU.'),
    ]);

    const second = card(format);
    respondWith([
      frame('CUSTOM', { name: 'ask_user_question', value: { toolData: second } }),
      finished('', [
        said('u1', 'plan the launch'), saved('t1', first), replied('b1'), said('s1', firstQuery), replied('b2', 'Planning for EU.'),
        said('u2', 'now the report'), saved('t2', second), replied('b3'),
      ]),
    ]);
    await streamMessageForSlot(slotId, 'now the report', request({ query: 'now the report' }));

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ status: 'pending' });
    expect(slot(slotId).pendingAskUserQuestion?.payload.questions.map((q) => q.uuid)).toEqual(['q-format']);
    expect(texts(slotId)[1]).toEqual(['assistant', 'Planning for EU.']);
  });

  it('stopping a resume leaves the card retryable with the answers kept', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-real/cancel': { status: 200, data: { cancelled: true } } });
    const payload = card(region);
    const slotId = await ask(payload);
    const answers = pick('q-region', ['q-region-o0']);
    submit(slotId, answers);
    const query = selections('"Which region?" → EU');

    let close!: (...lastFrames: string[]) => void;
    const encoder = new TextEncoder();
    fetchMock.mockResolvedValueOnce(new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(frame('TEXT_MESSAGE_START')));
        controller.enqueue(encoder.encode(frame('TEXT_MESSAGE_CONTENT', { delta: 'Working on EU' })));
        close = (...lastFrames) => {
          for (const f of lastFrames) controller.enqueue(encoder.encode(f));
          controller.close();
        };
      },
    }), { status: 200 }));

    const run = streamMessageForSlot(
      slotId,
      query,
      request({ query, conversationId: 'conv-real' }),
      { resumeAskUserQuestion: true },
    );
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toContain('Working on EU'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);
    vi.useRealTimers();

    expect(slot(slotId).isStreaming).toBe(false);
    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ status: 'submitted', answers });
    expect(texts(slotId)[0]).toEqual(['user', Q]);
    expect(texts(slotId).some(([, text]) => String(text).startsWith('User selections:'))).toBe(false);
  });

  it('Stop during a typed reply writes the partial onto its own turn and leaves the card closed', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-real/cancel': { status: 200, data: { cancelled: true } } });
    const payload = card(region);
    const slotId = await ask(payload, 'plan the launch');
    const cardRowId = slot(slotId).pendingAskUserQuestion!.assistantMessageId;

    respondWith({
      chunks: [frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Working on EU' })],
      hang: true,
    });
    const run = streamMessageForSlot(slotId, 'EU, please', request({ query: 'EU, please' }));
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Working on EU'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    await vi.advanceTimersByTimeAsync(5_000);
    vi.useRealTimers();
    slot(slotId).abortController?.abort();
    await run;

    expect(slot(slotId).messages[1].id).toBe(cardRowId);
    expect(getThreadMessagePlainText(slot(slotId).messages[1])).toBe('');
    expect(getThreadMessagePlainText(slot(slotId).messages[3])).toBe('Working on EU');
    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
  });

  it('a retried answer after a stopped resume closes the card once', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-real/cancel': { status: 200, data: { cancelled: true } } });
    const payload = card(region);
    const slotId = await ask(payload);
    const answers = pick('q-region', ['q-region-o0']);
    submit(slotId, answers);
    const query = selections('"Which region?" → EU');

    let close!: (...lastFrames: string[]) => void;
    const encoder = new TextEncoder();
    fetchMock.mockResolvedValueOnce(new Response(new ReadableStream<Uint8Array>({
      start(controller) {
        controller.enqueue(encoder.encode(frame('TEXT_MESSAGE_START')));
        controller.enqueue(encoder.encode(frame('TEXT_MESSAGE_CONTENT', { delta: 'Working on EU' })));
        close = (...lastFrames) => {
          for (const f of lastFrames) controller.enqueue(encoder.encode(f));
          controller.close();
        };
      },
    }), { status: 200 }));

    const run = streamMessageForSlot(
      slotId,
      query,
      request({ query, conversationId: 'conv-real' }),
      { resumeAskUserQuestion: true },
    );
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toContain('Working on EU'));
    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close();
    await run;
    await vi.advanceTimersByTimeAsync(5_000);
    vi.useRealTimers();

    submit(slotId, answers);
    await resume(slotId, query, 'EU it is.', [
      said('u1', Q), saved('t1', payload), replied('b1'), said('sel', query), replied('b2', 'EU it is.'),
    ]);

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ status: 'submitted', answers });
    expect(texts(slotId)).toEqual([['user', Q], ['assistant', 'EU it is.']]);
  });

  it('a stream that dies after the answer was sent leaves the card retryable with the answers kept', async () => {
    const payload = card(region);
    const slotId = await ask(payload);
    const answers = pick('q-region', ['q-region-o0']);
    submit(slotId, answers);

    respondWith([frame('RUN_ERROR', { message: 'offline' })]);
    await streamMessageForSlot(slotId, selections('"Which region?" → EU'), request(), { resumeAskUserQuestion: true });

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ status: 'pending', answers });
    expect(texts(slotId)).toEqual([['user', Q], ['assistant', '']]);
  });

  it('a retried answer after a failed one closes the card once', async () => {
    const payload = card(region);
    const slotId = await ask(payload);
    const answers = pick('q-region', ['q-region-o0']);
    submit(slotId, answers);
    const query = selections('"Which region?" → EU');

    respondWith([frame('RUN_ERROR', { message: 'offline' })]);
    await streamMessageForSlot(slotId, query, request({ query }), { resumeAskUserQuestion: true });
    submit(slotId, answers);
    await resume(slotId, query, 'EU it is.', [
      said('u1', Q), saved('t1', payload), replied('b1'), said('sel', query), replied('b2', 'EU it is.'),
    ]);

    expect(slot(slotId).pendingAskUserQuestion).toMatchObject({ status: 'submitted', answers });
    expect(texts(slotId)).toEqual([['user', Q], ['assistant', 'EU it is.']]);
  });

  it('a normal question after an answered card gets its own row and leaves the card alone', async () => {
    const payload = card(region);
    const slotId = await ask(payload, 'plan the launch');
    submit(slotId, pick('q-region', ['q-region-o0']));
    const query = selections('"Which region?" → EU');
    await resume(slotId, query, 'Planning for EU.', [
      said('u1', 'plan the launch'), saved('t1', payload), replied('b1'), said('sel', query), replied('b2', 'Planning for EU.'),
    ]);

    respondWith([
      frame('TEXT_MESSAGE_START'),
      frame('TEXT_MESSAGE_CONTENT', { delta: 'Budget is 10k.' }),
      finished('Budget is 10k.', [
        said('u1', 'plan the launch'), saved('t1', payload), replied('b1'), said('sel', query), replied('b2', 'Planning for EU.'),
        said('u2', 'and the budget?'), replied('b3', 'Budget is 10k.'),
      ]),
    ]);
    await streamMessageForSlot(slotId, 'and the budget?', request({ query: 'and the budget?' }));

    expect(texts(slotId)).toEqual([
      ['user', 'plan the launch'], ['assistant', 'Planning for EU.'], ['user', 'and the budget?'], ['assistant', 'Budget is 10k.'],
    ]);
    expect(slot(slotId).pendingAskUserQuestion?.status).not.toBe('pending');
  });
});

describe('a long run of questions, loaded one page at a time', () => {
  const COUNT = 17;
  const PAGE = 20;
  const pageOf = (rows: ConversationMessage[], page: number) => {
    const end = rows.length - (page - 1) * PAGE;
    return rows.slice(Math.max(0, end - PAGE), end);
  };
  const pagination = (rows: ConversationMessage[], page: number) => ({
    page,
    limit: PAGE,
    totalCount: rows.length,
    totalPages: Math.ceil(rows.length / PAGE),
    hasNextPage: page * PAGE < rows.length,
    hasPrevPage: page > 1,
  });
  const payload = (i: number) => ({
    name: 'ask_user_question',
    questions: [{
      uuid: `q${i}`,
      question: `Random question number ${i}?`,
      multiSelect: false,
      options: [
        { id: `q${i}-a`, label: i % 4 === 0 ? 'Yes, definitely' : 'Yes', isUserInput: false },
        { id: `q${i}-b`, label: 'No', isUserInput: false },
      ],
    }],
  });
  const answer = (i: number) => (i % 4 === 0 ? 'Yes, definitely' : 'Yes');

  function history(answered: number, finalReply = ''): ConversationMessage[] {
    const rows = [storedMessage({ _id: 'u0', messageType: 'user_query', content: 'ask me random questions' })];
    for (let i = 1; i <= COUNT; i += 1) {
      rows.push(
        storedMessage({ _id: `t${i}`, messageType: 'tool_call', tools: [{ toolName: 'ask_user_question', toolResult: payload(i) }] }),
        storedMessage({ _id: `b${i}`, messageType: 'bot_response', content: '' }),
      );
      if (i > answered) break;
      rows.push(storedMessage({
        _id: `s${i}`,
        messageType: 'user_query',
        content: `User selections:\n1. "Random question number ${i}?" → ${answer(i)}`,
      }));
    }
    if (finalReply) rows.push(storedMessage({ _id: 'b-final', messageType: 'bot_response', content: finalReply }));
    return rows;
  }

  function openAtFirstPage(rows: ConversationMessage[]): string {
    const slotId = newSlot('conv-1');
    const first = pageOf(rows, 1);
    const built = loadHistoricalMessages(first);
    useChatStore.getState().updateSlot(slotId, {
      messages: built.messages,
      rawMessages: first,
      pendingAskUserQuestion: built.unansweredAskUserQuestion,
      isInitialized: true,
      hasLoaded: true,
      messagePagination: { currentPage: 1, hasOlderMessages: pagination(rows, 1).hasNextPage, isLoadingOlder: false },
    });
    return slotId;
  }

  function serve(rows: ConversationMessage[], ...pages: number[]) {
    const get = vi.spyOn(apiClient, 'get');
    for (const page of pages) {
      get.mockResolvedValueOnce({
        data: { conversation: { messages: pageOf(rows, page), pagination: pagination(rows, page) } },
      });
    }
  }

  const cardRows = (id: string) =>
    slot(id).messages.filter((m) => (m.metadata?.custom as Record<string, unknown> | undefined)?.persistedAskUserQuestion);
  const cardQuestions = (id: string) => {
    const [row] = cardRows(id);
    const card = (row.metadata?.custom as { persistedAskUserQuestion: { questions: Array<{ question: string }> } }).persistedAskUserQuestion;
    return card.questions.map((q) => Number(q.question.replace(/\D/g, '')));
  };
  const all = Array.from({ length: COUNT }, (_, i) => i + 1);

  it('first shows only the questions of the newest page', () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);

    expect(cardQuestions(slotId)).toEqual([11, 12, 13, 14, 15, 16, 17]);
  });

  it('gives back every question as one card once all pages are loaded', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    serve(rows, 2, 3);

    await loadOlderMessagesForSlot(slotId);
    await loadOlderMessagesForSlot(slotId);

    expect(cardRows(slotId)).toHaveLength(1);
    expect(cardQuestions(slotId)).toEqual(all);
    expect(slot(slotId).messagePagination).toEqual({ currentPage: 3, hasOlderMessages: false, isLoadingOlder: false });
  });

  it('shows what a full reload shows, row for row', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    serve(rows, 2, 3);

    await loadOlderMessagesForSlot(slotId);
    await loadOlderMessagesForSlot(slotId);

    expect(slot(slotId).messages).toEqual(loadHistoricalMessages(rows).messages);
    expect(slot(slotId).pendingAskUserQuestion).toEqual(loadHistoricalMessages(rows).unansweredAskUserQuestion);
  });

  const rowAnswers = (id: string) =>
    ((cardRows(id)[0]?.metadata?.custom as { persistedAskUserQuestionAnswers?: Record<string, { selectedOptionIds: string[] }> })
      ?.persistedAskUserQuestionAnswers ?? {});

  it('keeps the answers of the older questions after each page', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    serve(rows, 2, 3);

    await loadOlderMessagesForSlot(slotId);
    const afterSecond = Object.keys(rowAnswers(slotId));
    await loadOlderMessagesForSlot(slotId);
    const afterThird = Object.keys(rowAnswers(slotId));

    expect(afterSecond.length).toBeGreaterThan(6);
    expect(afterThird).toEqual(all.slice(0, -1).map((i) => `q${i}`));
  });

  it('keeps the last question open and bound to a card row after every page', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    serve(rows, 2, 3);

    for (let page = 2; page <= 3; page += 1) {
      await loadOlderMessagesForSlot(slotId);
      const pending = slot(slotId).pendingAskUserQuestion;
      expect(pending?.status).toBe('pending');
      expect(cardRows(slotId).map((m) => m.id)).toContain(pending?.assistantMessageId);
    }
    expect(cardRows(slotId).map((m) => m.id)).toEqual([slot(slotId).pendingAskUserQuestion?.assistantMessageId]);
  });

  it('reads an answer with a comma correctly on an older page', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    serve(rows, 2, 3);

    await loadOlderMessagesForSlot(slotId);
    await loadOlderMessagesForSlot(slotId);

    const answers = rowAnswers(slotId);
    expect(answers.q4.selectedOptionIds).toEqual(['q4-a']);
    expect(answers.q8.selectedOptionIds).toEqual(['q8-a']);
    expect(Object.values(answers).every((a) => a.selectedOptionIds.length === 1)).toBe(true);
  });

  it('keeps an answer the user picked but has not sent yet', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers: {
          ...slot(slotId).pendingAskUserQuestion!.answers,
          q17: { questionUuid: 'q17', selectedOptionIds: ['q17-b'], userInputs: {} },
        },
      },
    });
    serve(rows, 2, 3);

    await loadOlderMessagesForSlot(slotId);
    await loadOlderMessagesForSlot(slotId);

    expect(slot(slotId).pendingAskUserQuestion?.answers.q17.selectedOptionIds).toEqual(['q17-b']);
  });

  it('closes the whole card with every answer when the run ended in a reply', async () => {
    const rows = history(COUNT, 'That was fun.');
    const slotId = openAtFirstPage(rows);
    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
    serve(rows, 2, 3);

    await loadOlderMessagesForSlot(slotId);
    await loadOlderMessagesForSlot(slotId);

    expect(slot(slotId).pendingAskUserQuestion).toBeNull();
    expect(cardRows(slotId)).toHaveLength(1);
    const custom = cardRows(slotId)[0].metadata?.custom as { persistedAskUserQuestionAnswers: Record<string, unknown> };
    expect(Object.keys(custom.persistedAskUserQuestionAnswers)).toHaveLength(COUNT);
    expect(texts(slotId)).toEqual([['user', 'ask me random questions'], ['assistant', 'That was fun.']]);
  });

  it('puts the user message and the card in order once the first page of the chat arrives', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    serve(rows, 2, 3);

    await loadOlderMessagesForSlot(slotId);
    expect(slot(slotId).messages[0].role).toBe('assistant');
    await loadOlderMessagesForSlot(slotId);

    expect(slot(slotId).messages.map((m) => m.role)).toEqual(['user', 'assistant']);
  });

  it('does not rebuild a thread that has live rows in it, and still prepends the older page', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    const live = { id: 'live-row', role: 'assistant' as const, content: [{ type: 'text' as const, text: 'streaming' }] };
    useChatStore.getState().updateSlot(slotId, { messages: [...slot(slotId).messages, live] });
    serve(rows, 2);

    await loadOlderMessagesForSlot(slotId);

    const ids = slot(slotId).messages.map((m) => m.id);
    expect(ids[ids.length - 1]).toBe('live-row');
    expect(ids.length).toBeGreaterThan(2);
  });

  it('does not rebuild while an answer is streaming', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    useChatStore.getState().updateSlot(slotId, { isStreaming: true });
    serve(rows, 2);

    await loadOlderMessagesForSlot(slotId);

    expect(slot(slotId).rawMessages).toEqual(pageOf(rows, 1));
    expect(slot(slotId).messages.length).toBeGreaterThan(0);
  });

  it('a page that adds nothing new ends the paging', async () => {
    const rows = history(COUNT - 1);
    const slotId = openAtFirstPage(rows);
    serve(rows, 1);

    await loadOlderMessagesForSlot(slotId);

    expect(slot(slotId).messagePagination).toEqual({ currentPage: 2, hasOlderMessages: false, isLoadingOlder: false });
  });
});

describe('an answer that finishes while another chat is open', () => {
  const toasts = () => useToastStore.getState().toasts;
  const unread = () => [...useChatStore.getState().unreadConversationIds];

  /** Open `other` as the visible chat, so `slotId` runs in the background. */
  function viewAnotherChat(): string {
    const other = useChatStore.getState().createSlot('conv-other');
    useChatStore.setState({ activeSlotId: other });
    return other;
  }

  beforeEach(() => {
    useChatStore.setState({ unreadConversationIds: new Set() });
  });

  it('tells the user a new chat is ready and marks it unread', async () => {
    const slotId = newSlot();
    viewAnotherChat();
    respondWith([
      frame('CUSTOM', { name: 'conversation_created', value: { conversationId: 'conv-real', title: 'Quarterly revenue' } }),
      frame('RUN_FINISHED', { result: { conversation: finishedConversation('Revenue was $4.2M.') } }),
    ]);

    await streamMessageForSlot(slotId, Q, request());

    expect(toasts().map((t) => ({ variant: t.variant, title: t.title, description: t.description, href: t.action?.href }))).toEqual([
      // It opens the chat at the answer that finished.
      { variant: 'info', title: 'Answer ready', description: 'Quarterly revenue', href: '/chat/?conversationId=conv-real&messageId=a1' },
    ]);
    expect(unread()).toEqual(['conv-real']);
  });

  it('does the same for a new message in an existing chat', async () => {
    const slotId = newSlot('conv-old');
    viewAnotherChat();
    useChatStore.setState({ conversations: [{ id: 'conv-old', title: 'Old chat' } as never] });
    respondWith([frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation('ok'), _id: 'conv-old' } } })]);

    await streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-old' }));

    expect(toasts()).toHaveLength(1);
    expect(toasts()[0].description).toBe('Old chat');
    expect(unread()).toEqual(['conv-old']);
  });

  it('does the same when a regenerated answer is saved', async () => {
    const slotId = newSlot('conv-1');
    viewAnotherChat();
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new' }), frame('RUN_FINISHED', { result: {} })]);
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: { ...finishedConversation('new answer'), id: 'conv-1' } },
    });

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    expect(toasts().map((t) => t.title)).toEqual(['Answer ready']);
    expect(unread()).toEqual(['conv-1']);
  });

  it('says nothing when the user is watching that chat', async () => {
    const slotId = newSlot('conv-old');
    respondWith([frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation('ok'), _id: 'conv-old' } } })]);

    await streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-old' }));

    expect(toasts()).toEqual([]);
    expect(unread()).toEqual([]);
  });

  it('says nothing about a regenerated answer the user is watching', async () => {
    const slotId = newSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    respondWith([frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'new' }), frame('RUN_FINISHED', { result: {} })]);
    vi.spyOn(apiClient, 'get').mockResolvedValueOnce({
      data: { conversation: { ...finishedConversation('new answer'), id: 'conv-1' } },
    });

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    expect(toasts()).toEqual([]);
    expect(unread()).toEqual([]);
  });

  it('still tells the user when they have left the chat area', async () => {
    const slotId = newSlot('conv-old');
    window.history.replaceState(null, '', '/knowledge-base/');
    respondWith([frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation('ok'), _id: 'conv-old' } } })]);

    await streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-old' }));

    expect(toasts().map((t) => t.title)).toEqual(['Answer ready']);
    expect(unread()).toEqual(['conv-old']);
  });

  it('says nothing when the answer fails', async () => {
    const slotId = newSlot('conv-old');
    viewAnotherChat();
    respondWith([frame('RUN_ERROR', { message: 'The AI model is not responding right now.', code: 'stream_error' })]);

    await streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-old' }));

    expect(toasts()).toEqual([]);
    expect(unread()).toEqual([]);
  });

  it('says nothing when a regenerate request fails', async () => {
    const slotId = newSlot('conv-1');
    viewAnotherChat();
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { id: 'q1', role: 'user', content: [{ type: 'text', text: 'Q' }] },
        { id: 'a1', role: 'assistant', content: [{ type: 'text', text: 'old answer' }] },
      ],
    });
    respondWith(jsonResponse(500, {}));

    await streamRegenerateForSlot(slotId, 'a1', { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' });

    expect(toasts()).toEqual([]);
    expect(unread()).toEqual([]);
  });

  it('says nothing when the user stopped the run, even if the server still finishes it', async () => {
    fakeApi({ 'POST /api/v1/conversations/conv-1/cancel': { status: 200, data: { cancelled: true } } });
    const slotId = newSlot('conv-1');
    viewAnotherChat();
    const encoder = new TextEncoder();
    let close!: (...lastFrames: string[]) => void;
    fetchMock.mockResolvedValueOnce(
      new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode(frame('TEXT_MESSAGE_START')));
            controller.enqueue(encoder.encode(frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue was' })));
            close = (...lastFrames) => {
              for (const f of lastFrames) controller.enqueue(encoder.encode(f));
              controller.close();
            };
          },
        }),
        { status: 200 },
      ),
    );
    const run = streamMessageForSlot(slotId, Q, request({ conversationId: 'conv-1' }));
    await vi.waitFor(() => expect(slot(slotId).streamingContent).toBe('Revenue was'));

    vi.useFakeTimers();
    cancelStreamForSlot(slotId);
    close(frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation('Revenue was'), _id: 'conv-1' } } }));
    await run;
    await vi.advanceTimersByTimeAsync(5_000);
    vi.useRealTimers();

    expect(slot(slotId).isStreaming).toBe(false);
    expect(toasts()).toEqual([]);
    expect(unread()).toEqual([]);
  });
});
describe('a slot shown beside the active one', () => {
  /** A body the test feeds frame by frame, then closes. */
  function openBody() {
    const encoder = new TextEncoder();
    let controller!: ReadableStreamDefaultController<Uint8Array>;
    fetchMock.mockResolvedValueOnce(new Response(new ReadableStream<Uint8Array>({ start: (c) => { controller = c; } })));
    return {
      push: (...frames: string[]) => frames.forEach((f) => controller.enqueue(encoder.encode(f))),
      close: () => controller.close(),
    };
  }

  /** Streams into a slot that is not the active one; its second chunk comes 20 ms after the first. */
  async function streamBesideActive(onScreen: boolean) {
    let now = 1_000_000;
    vi.spyOn(Date, 'now').mockImplementation(() => now);
    vi.spyOn(chatExtension.slot, 'isOnScreen').mockImplementation((s) => onScreen && s.convId === 'conv-side');
    newSlot('conv-active');
    const side = useChatStore.getState().createSlot('conv-side');
    const body = openBody();
    const run = streamMessageForSlot(side, Q, request({ conversationId: 'conv-side' }));
    body.push(frame('TEXT_MESSAGE_START'), frame('TEXT_MESSAGE_CONTENT', { delta: 'Revenue ' }));
    await vi.waitFor(() => expect(slot(side).streamingContent).toBe('Revenue '));
    now += 20;
    body.push(frame('TEXT_MESSAGE_CONTENT', { delta: 'was $4.2M.' }));
    return { side, finish: () => (body.close(), run) };
  }

  it('streams at the active slot\'s rate', async () => {
    const { side, finish } = await streamBesideActive(true);

    await vi.waitFor(() => expect(slot(side).streamingContent).toBe('Revenue was $4.2M.'), { timeout: 150 });
    await finish();
  });

  it('a background slot keeps its slower rate', async () => {
    const { side, finish } = await streamBesideActive(false);

    await new Promise((resolve) => setTimeout(resolve, 60));
    expect(slot(side).streamingContent).toBe('Revenue ');
    await finish();
  });
});

describe('a turn that asks twice, live, as one box', () => {
  const card = (uuid: string, question: string, userIntent: string) => ({
    name: 'ask_user_question',
    userIntent,
    questions: [{ uuid, question, multiSelect: false, options: [{ id: `${uuid}-a`, label: 'Platform', isUserInput: false }, { id: `${uuid}-b`, label: 'Mobile', isUserInput: false }] }],
  });
  const team = card('q-team', 'Which team are you on?', 'Release steps differ by team.');
  const release = card('q-release', 'Which release do you mean?', 'Platform ships two releases.');
  const askPart = (id: string) => ({ type: 'tool_call', toolCallId: id, toolName: 'internaltools__ask_user_question', status: 'completed' });
  const searchPart = (id: string) => ({ type: 'tool_call', toolCallId: id, toolName: 'knowledgegraph__search', status: 'completed' });
  const said = (id: string, content: string) => storedMessage({ _id: id, messageType: 'user_query', content });
  const saved = (id: string, payload: object) =>
    storedMessage({ _id: id, messageType: 'tool_call', tools: [{ toolName: 'ask_user_question', toolResult: payload }] } as Partial<ConversationMessage>);
  const replied = (id: string, parts: object[], content = '') =>
    storedMessage({ _id: id, messageType: 'bot_response', content, parts } as Partial<ConversationMessage>);
  const picked = 'User selections:\n1. "Which team are you on?" → Platform';
  const run1 = [said('u1', Q), saved('t1', team), replied('b1', [{ type: 'text', content: 'Checking your team first.' }, searchPart('s1'), askPart('ask-1')])];
  const run2 = [said('sel', picked), saved('t2', release), replied('b2', [searchPart('s2'), askPart('ask-2')])];
  const asksOn = (parts: MessagePart[] | undefined) =>
    (parts ?? []).filter((p) => p.toolName?.includes('ask_user_question'));

  async function askFirst(): Promise<string> {
    const slotId = newSlot();
    respondWith([
      frame('TOOL_CALL_START', { toolCallId: 's1', toolCallName: 'knowledgegraph__search' }),
      frame('TOOL_CALL_RESULT', { toolCallId: 's1', content: 'found', status: 'completed' }),
      frame('TOOL_CALL_START', { toolCallId: 'ask-1', toolCallName: 'internaltools__ask_user_question' }),
      frame('TOOL_CALL_RESULT', { toolCallId: 'ask-1', content: JSON.stringify(team), status: 'completed' }),
      frame('CUSTOM', { name: 'ask_user_question', value: { toolData: team } }),
      frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation(''), messages: run1 } } }),
    ]);
    await streamMessageForSlot(slotId, Q, request());
    useChatStore.getState().updateSlot(slotId, {
      pendingAskUserQuestion: {
        ...slot(slotId).pendingAskUserQuestion!,
        answers: { 'q-team': { questionUuid: 'q-team', selectedOptionIds: ['q-team-a'], userInputs: {} } },
        status: 'submitted',
      },
    });
    return slotId;
  }

  it('draws the answered card in the box as soon as the run carries on', async () => {
    const slotId = await askFirst();
    respondWith({ chunks: [frame('TOOL_CALL_START', { toolCallId: 's2', toolCallName: 'knowledgegraph__search' })], hang: true });
    const run = streamMessageForSlot(slotId, picked, request({ query: picked }), { resumeAskUserQuestion: true });
    await vi.waitFor(() => expect(slot(slotId).streamingParts.map((p) => p.toolCallId)).toEqual([undefined, 's1', 'ask-1', 's2']));

    // The first run's narration stays in the box while the next run streams.
    expect(slot(slotId).streamingParts[0]).toMatchObject({ content: 'Checking your team first.', settled: true });
    const [answered] = asksOn(slot(slotId).streamingParts);
    expect(answered.question?.payload.userIntent).toBe('Release steps differ by team.');
    expect(answered.question?.answers?.['q-team'].selectedOptionIds).toEqual(['q-team-a']);

    slot(slotId).abortController?.abort();
    await run;
  });

  it('opens the next card on its own question, and the saved turn reads as a reload does', async () => {
    const slotId = await askFirst();
    respondWith([
      frame('TOOL_CALL_START', { toolCallId: 's2', toolCallName: 'knowledgegraph__search' }),
      frame('TOOL_CALL_RESULT', { toolCallId: 's2', content: 'found', status: 'completed' }),
      frame('TOOL_CALL_START', { toolCallId: 'ask-2', toolCallName: 'internaltools__ask_user_question' }),
      frame('TOOL_CALL_RESULT', { toolCallId: 'ask-2', content: JSON.stringify(release), status: 'completed' }),
      frame('CUSTOM', { name: 'ask_user_question', value: { toolData: release } }),
      frame('RUN_FINISHED', { result: { conversation: { ...finishedConversation(''), messages: [...run1, ...run2] } } }),
    ]);
    await streamMessageForSlot(slotId, picked, request({ query: picked }), { resumeAskUserQuestion: true });

    const pending = slot(slotId).pendingAskUserQuestion;
    expect(pending?.status).toBe('pending');
    expect(pending?.payload.questions.map((q) => q.uuid)).toEqual(['q-release']);
    expect(pending?.answers).toEqual({});

    const live = slot(slotId).messages[1].metadata?.custom?.persistedParts as MessagePart[];
    const reloaded = loadHistoricalMessages([...run1, ...run2]).messages[1].metadata?.custom?.persistedParts as MessagePart[];
    expect(live.map((p) => p.toolCallId)).toEqual([undefined, 's1', 'ask-1', 's2', 'ask-2']);
    expect(asksOn(live).map((p) => p.question?.answers)).toEqual(asksOn(reloaded).map((p) => p.question?.answers));
    expect(asksOn(live).map((p) => p.question?.payload.userIntent)).toEqual(['Release steps differ by team.', undefined]);
  });
});
