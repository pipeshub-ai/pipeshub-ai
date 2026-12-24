/** A message that could not be sent is announced once (`onStreamFailure`); what the person stopped, or the server knows of, is not. */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import { AxiosError } from 'axios';
import { installMemoryStorage, jsonResponse, jwtExpiringIn, sseFrame, sseResponse } from '@/lib/api/__tests__/sse-response';
import type { StreamChatRequest } from '../types';

installMemoryStorage();

vi.mock('@/config', async () => {
  const auth = await vi.importActual<typeof import('@/lib/store/auth-store')>('@/lib/store/auth-store');
  const { defaultChatExtension } = await vi.importActual<typeof import('@/app/(main)/chat/chat-extension')>(
    '@/app/(main)/chat/chat-extension',
  );
  return { ...auth, logoutAndRedirect: vi.fn(), chatExtension: defaultChatExtension };
});

const { useAuthStore } = await import('@/lib/store/auth-store');
const { useChatStore } = await import('../store');
const { streamMessageForSlot, streamRegenerateForSlot, cancelStreamForSlot } = await import('../streaming');
const { fakeApi } = await import('@/lib/api/__tests__/fake-api');
const { CHAT_STREAM_ERROR_MESSAGES } = await import('@/lib/api/stream-errors');
const { onStreamFailure } = await import('@/lib/api/stream-failures');
const { useToastStore } = await import('@/lib/store/toast-store');

const fetchMock = vi.fn<typeof fetch>();
const heard = vi.fn();
let stopListening = () => {};
const Q = 'What was Q3 revenue?';
const request = (conversationId?: string) =>
  ({ query: Q, modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5', chatMode: 'quick', filters: { apps: [], kb: [] }, conversationId }) as unknown as StreamChatRequest;
const frame = (type: string, fields: Record<string, unknown> = {}) => sseFrame(type, { type, ...fields });

function openChat(convId: string | null = null): string {
  const slotId = useChatStore.getState().createSlot(convId);
  useChatStore.getState().updateSlot(slotId, { isInitialized: true });
  useChatStore.setState({ activeSlotId: slotId });
  return slotId;
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.spyOn(console, 'warn').mockImplementation(() => {});
  fetchMock.mockReset();
  heard.mockReset();
  stopListening = onStreamFailure(heard);
  vi.stubGlobal('fetch', fetchMock);
  useAuthStore.setState({ accessToken: jwtExpiringIn(7200), refreshToken: 'r' });
  useChatStore.setState({ slots: {}, activeSlotId: null });
  useToastStore.getState().clearAll();
});
afterEach(() => {
  stopListening();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe('a message that could not be sent', () => {
  it('refused by the server is announced once, with its status and code', async () => {
    fetchMock.mockResolvedValue(jsonResponse(500, { error: { code: 'INTERNAL_ERROR', message: 'Internal error' } }));
    await streamMessageForSlot(openChat(), Q, request());
    expect(heard).toHaveBeenCalledTimes(1);
    expect(heard.mock.calls[0][0]).toMatchObject({ status: 500, code: 'INTERNAL_ERROR' });
  });

  it('with no connection is announced once', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
    await streamMessageForSlot(openChat(), Q, request());
    expect(heard).toHaveBeenCalledTimes(1);
    expect(heard.mock.calls[0][0].status).toBeUndefined();
  });

  it('whose connection was lost and never found again is announced once, when it is given up', async () => {
    fakeApi({
      'GET /api/v1/conversations/conv-1/': () => ({ status: 404, data: { message: 'Not found' } }),
    });
    fetchMock.mockImplementationOnce(async (_url, init) =>
      sseResponse({ chunks: [frame('TEXT_MESSAGE_START')], failWith: new TypeError('network error'), signal: init?.signal }));
    const done = streamMessageForSlot(openChat('conv-1'), Q, request('conv-1'));
    await vi.advanceTimersByTimeAsync(120_000);
    await done;
    expect(heard).toHaveBeenCalledTimes(1);
  });
});

it("the run's own failure, which the server logged, is not announced", async () => {
  fetchMock.mockResolvedValue(sseResponse([frame('RUN_STARTED'), frame('RUN_ERROR', { message: 'The model is overloaded.' })]));
  const slotId = openChat();
  await streamMessageForSlot(slotId, Q, request());
  expect(useChatStore.getState().slots[slotId].isStreaming).toBe(false);
  expect(heard).not.toHaveBeenCalled();
});

it('Stop is not announced', async () => {
  fakeApi({
    'POST /api/v1/conversations/conv-1/cancel': (config) => {
      throw new AxiosError('Network Error', 'ERR_NETWORK', config);
    },
  });
  fetchMock.mockImplementationOnce(async (_url, init) => sseResponse({ chunks: [frame('TEXT_MESSAGE_START')], hang: true, signal: init?.signal }));
  const slotId = openChat('conv-1');
  const done = streamMessageForSlot(slotId, Q, request('conv-1'));
  await vi.advanceTimersByTimeAsync(100);
  expect(useChatStore.getState().slots[slotId].isStreaming).toBe(true);
  cancelStreamForSlot(slotId);
  await vi.advanceTimersByTimeAsync(120_000);
  await done;
  expect(useChatStore.getState().slots[slotId].isStreaming).toBe(false);
  expect(heard).not.toHaveBeenCalled();
});

describe('a regenerate that fails', () => {
  // Named, so the models are not fetched first.
  const MODEL = { modelKey: 'm1', modelName: 'gpt-5', modelFriendlyName: 'GPT-5' };
  const answered = () => {
    const slotId = openChat('conv-1');
    useChatStore.getState().updateSlot(slotId, {
      messages: [
        { role: 'user', id: 'u1', content: [{ type: 'text', text: Q }] },
        { role: 'assistant', id: 'a1', content: [{ type: 'text', text: 'Old' }], metadata: { custom: { messageId: 'a1' } } },
      ],
    });
    return slotId;
  };
  const slot = (id: string) => useChatStore.getState().slots[id];
  const saidUnderOldAnswer = (id: string, text: string) => {
    expect(slot(id)).toMatchObject({ isStreaming: false, regenerateFailure: { messageId: 'a1', text } });
    expect(slot(id).messages.map((m) => (m.content as { text: string }[])[0].text)).toEqual([Q, 'Old']);
    expect(useToastStore.getState().toasts).toEqual([]);
    expect(heard).toHaveBeenCalledTimes(1);
  };

  it.each([
    ['a server error', async () => jsonResponse(500, {}), CHAT_STREAM_ERROR_MESSAGES.unavailable],
    ['an ended session', async () => jsonResponse(401, {}), CHAT_STREAM_ERROR_MESSAGES.sessionExpired],
    [
      'the run failing midway',
      async () => sseResponse([frame('RUN_STARTED'), frame('TEXT_MESSAGE_START'), frame('RUN_ERROR', { message: 'The model is overloaded.' })]),
      'The model is overloaded.',
    ],
  ])('says so under the old answer, once: %s', async (_what, reply, text) => {
    fetchMock.mockImplementation(reply);
    const slotId = answered();
    await streamRegenerateForSlot(slotId, 'a1', MODEL);
    saidUnderOldAnswer(slotId, text);
  });

  it('says so with no connection, once the server is given up on', async () => {
    fakeApi({ 'GET /api/v1/conversations/conv-1/': () => ({ status: 404, data: { message: 'Not found' } }) });
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
    const slotId = answered();
    const done = streamRegenerateForSlot(slotId, 'a1', MODEL);
    await vi.advanceTimersByTimeAsync(120_000);
    await done;
    saidUnderOldAnswer(slotId, CHAT_STREAM_ERROR_MESSAGES.offline);
  });

  it('Try again runs the same regenerate and takes the message away', async () => {
    const slotId = answered();
    fetchMock.mockResolvedValueOnce(jsonResponse(500, {}));
    const filters = { apps: ['drive'], kb: [] };
    await streamRegenerateForSlot(slotId, 'a1', MODEL, filters);
    fetchMock.mockImplementationOnce(async (_url, init) => sseResponse({ chunks: [frame('TEXT_MESSAGE_START')], hang: true, signal: init?.signal }));
    slot(slotId).regenerateFailure!.retry();
    await vi.advanceTimersByTimeAsync(100);
    expect(slot(slotId)).toMatchObject({ isStreaming: true, regenerateMessageId: 'a1', regenerateFailure: null });
    expect(JSON.parse(String(fetchMock.mock.calls[1][1]?.body)).filters).toEqual(filters);
    slot(slotId).abortController?.abort();
  });

  it('Stop says nothing', async () => {
    fakeApi({
      'POST /api/v1/conversations/conv-1/cancel': (config) => {
        throw new AxiosError('Network Error', 'ERR_NETWORK', config);
      },
    });
    fetchMock.mockImplementationOnce(async (_url, init) => sseResponse({ chunks: [frame('TEXT_MESSAGE_START')], hang: true, signal: init?.signal }));
    const slotId = answered();
    const done = streamRegenerateForSlot(slotId, 'a1', MODEL);
    await vi.advanceTimersByTimeAsync(100);
    cancelStreamForSlot(slotId);
    await vi.advanceTimersByTimeAsync(120_000);
    await done;
    expect(slot(slotId).isStreaming).toBe(false);
    expect(slot(slotId).regenerateFailure ?? null).toBeNull();
    expect(heard).not.toHaveBeenCalled();
  });

  it('is forgotten when the chat is left, but kept for a chat it failed in meanwhile', async () => {
    const slotId = answered();
    fetchMock.mockImplementation(async () => jsonResponse(500, {}));
    await streamRegenerateForSlot(slotId, 'a1', MODEL);
    const other = useChatStore.getState().createSlot('conv-2');
    useChatStore.getState().setActiveSlot(slotId);
    expect(slot(slotId).regenerateFailure).toBeTruthy();
    useChatStore.getState().setActiveSlot(other);
    expect(slot(slotId).regenerateFailure).toBeNull();

    await streamRegenerateForSlot(slotId, 'a1', MODEL);
    useChatStore.getState().setActiveSlot(slotId);
    expect(slot(slotId).regenerateFailure).toBeTruthy();
    useChatStore.getState().clearActiveSlot();
    expect(slot(slotId).regenerateFailure).toBeNull();
  });

  it('with an edited question says so in a toast, which is not announced as well', async () => {
    const slotId = answered();
    fetchMock.mockResolvedValueOnce(jsonResponse(403, { error: { code: 'FORBIDDEN', message: 'You can no longer ask in this chat.' } }));
    await streamRegenerateForSlot(slotId, 'a1', MODEL, undefined, { query: 'Q4?' });
    expect(useToastStore.getState().toasts.map((t) => t.title)).toEqual(['You can no longer ask in this chat.']);
    expect(slot(slotId).regenerateFailure ?? null).toBeNull();
    expect(heard).not.toHaveBeenCalled();
  });
});
