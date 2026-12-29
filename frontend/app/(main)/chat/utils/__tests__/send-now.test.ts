/**
 * Send now: a queued question joins the running durable task as a message and the answer goes on. A classic answer
 * cannot read a message midway, so it offers no Send now and never stops for it.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { renderHook } from '@testing-library/react';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import '@/lib/__tests__/test-i18n';

installMemoryStorage();

const run = vi.hoisted(() => ({
  cancelled: [] as string[],
  streamed: [] as string[],
  /** Set once the store is loaded: the mocks can't import it (the store loads streaming). */
  onCancel: (_slotId: string) => {},
  onStream: (_slotId: string) => {},
}));

const steer = vi.hoisted(() => ({
  calls: [] as Array<{ slotId: string; query: string; files: unknown[] }>,
  outcome: { status: 'queued', messageSeq: 7 } as { status: string; messageSeq?: number; code?: string | null },
}));

const config = vi.hoisted(() => ({ chatExtension: null as unknown, chatSlots: null as unknown }));
vi.mock('@/config', () => ({
  useAuthStore: { getState: () => ({}) },
  logoutAndRedirect: vi.fn(),
  get chatExtension() {
    return config.chatExtension;
  },
  get chatSlots() {
    return config.chatSlots;
  },
}));
vi.mock('@/app/(main)/chat/streaming', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/chat/streaming')>()),
  // As the real Stop does first: the slot is `stopping` until the run settles.
  cancelStreamForSlot: (slotId: string) => {
    run.cancelled.push(slotId);
    run.onCancel(slotId);
  },
  streamMessageForSlot: (slotId: string, query: string) => {
    run.streamed.push(query);
    run.onStream(slotId);
    return Promise.resolve();
  },
}));
vi.mock('@/app/(main)/chat/steering', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/chat/steering')>()),
  steerRunningTask: (slotId: string, query: string, files: unknown[]) => {
    steer.calls.push({ slotId, query, files });
    return Promise.resolve(steer.outcome);
  },
}));
vi.mock('@/app/(main)/chat/runtime', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/chat/runtime')>()),
  buildStreamChatRequestForSlot: (_slotId: string, query: string) => ({ query }),
}));

const { useChatStore } = await import('@/app/(main)/chat/store');
run.onCancel = (slotId) => useChatStore.getState().updateSlot(slotId, { stopping: true });
run.onStream = (slotId) => useChatStore.getState().updateSlot(slotId, { isStreaming: true });
const { defaultChatExtension, defaultChatSlots } = await import('../../chat-extension');
config.chatExtension = defaultChatExtension;
config.chatSlots = defaultChatSlots;
const { queueOf, queueSend, requeueFirst } = await import('../queued-send');
const { canSendNow, sendFirstQueuedNow, sendQueuedNow } = await import('../send-now');
const { useSendWhenFree } = await import('../../hooks/use-send-when-free');

const initialState = useChatStore.getState();

/** A chat of yours whose answer is streaming. */
function streamingChat(convId = 'conv-1') {
  const slotId = useChatStore.getState().createSlot(convId);
  useChatStore.getState().updateSlot(slotId, { isInitialized: true, isOwner: true, isStreaming: true });
  useChatStore.setState({ activeSlotId: slotId });
  return slotId;
}

/** A chat of yours whose durable run streams. */
function durableChat(convId = 'conv-1') {
  const slotId = streamingChat(convId);
  useChatStore.getState().updateSlot(slotId, { durableRun: { agentId: null, sessionId: 's1', runId: 'run-1' } as never });
  return slotId;
}

const slot = (id: string) => useChatStore.getState().slots[id];
const queries = (id: string) => queueOf(slot(id)).map((q) => q.query);
const idOf = (slotId: string, query: string) => queueOf(slot(slotId)).find((q) => q.query === query)!.clientMessageId;
/** The stopped run reports back: the chat is free. */
const stopSettles = (slotId: string) => useChatStore.getState().updateSlot(slotId, { isStreaming: false, stopping: false });

beforeEach(() => {
  run.cancelled.length = 0;
  run.streamed.length = 0;
  steer.calls.length = 0;
  steer.outcome = { status: 'queued', messageSeq: 7 };
  window.sessionStorage.clear();
  useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
});

describe('canSendNow', () => {
  it('only for a durable run of this tab that is not being stopped', () => {
    const slotId = durableChat();
    expect(canSendNow(slot(slotId))).toBe(true);
    useChatStore.getState().updateSlot(slotId, { stopping: true });
    expect(canSendNow(slot(slotId))).toBe(false);
    useChatStore.getState().updateSlot(slotId, { isStreaming: false, stopping: false });
    expect(canSendNow(slot(slotId))).toBe(false);
    expect(canSendNow(undefined)).toBe(false);
  });

  it('not for a classic answer, which cannot read a message midway', () => {
    expect(canSendNow(slot(streamingChat()))).toBe(false);
  });

  it('not when the extension holds the queue', () => {
    const slotId = durableChat();
    const held = vi.spyOn(defaultChatExtension.queue, 'isHeld').mockReturnValue(true);
    try {
      expect(canSendNow(slot(slotId))).toBe(false);
    } finally {
      held.mockRestore();
    }
  });
});

describe('sendQueuedNow', () => {
  const FILE = { recordId: 'r1', recordName: 'q3.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v1' };
  const settle = () => new Promise((resolve) => setTimeout(resolve, 0));

  it('adds the question to the running task, with its files, and does not stop the answer', async () => {
    const slotId = durableChat();
    queueSend(slotId, { query: 'a' });
    queueSend(slotId, { query: 'b', attachments: [FILE] });

    expect(sendQueuedNow(slotId, idOf(slotId, 'b'))).toBe(true);
    await settle();

    expect(run.cancelled).toEqual([]);
    expect(steer.calls).toEqual([{ slotId, query: 'b', files: [FILE] }]);
    expect(queries(slotId)).toEqual(['a']);
    expect(slot(slotId).queuedSteers).toEqual([{ messageSeq: 7, text: 'b' }]);
    expect(slot(slotId).isStreaming).toBe(true);
  });

  it('puts it back first when the task ended meanwhile, for the queue to send as the next turn', async () => {
    const slotId = durableChat();
    queueSend(slotId, { query: 'a' });
    queueSend(slotId, { query: 'b' });
    steer.outcome = { status: 'not_active' };

    sendQueuedNow(slotId, idOf(slotId, 'b'));
    await settle();

    expect(queries(slotId)).toEqual(['b', 'a']);
    expect(queueOf(slot(slotId))[0].failed).toBeUndefined();
  });

  it('puts it back first with the reason when the task refuses it', async () => {
    const slotId = durableChat();
    queueSend(slotId, { query: 'a' });
    steer.outcome = { status: 'refused', code: null };

    sendQueuedNow(slotId, idOf(slotId, 'a'));
    await settle();

    expect(queueOf(slot(slotId))[0].query).toBe('a');
    expect(queueOf(slot(slotId))[0].failed).toBeTruthy();
    expect(run.cancelled).toEqual([]);
  });

  it('does nothing for a classic answer: it never stops it, and the question keeps waiting', () => {
    const slotId = streamingChat();
    queueSend(slotId, { query: 'a' });
    expect(sendQueuedNow(slotId, idOf(slotId, 'a'))).toBe(false);
    expect(run.cancelled).toEqual([]);
    expect(steer.calls).toEqual([]);
    expect(queries(slotId)).toEqual(['a']);
  });

  it('does nothing while the run is being stopped, for a question the queue lacks, or for a refused one', () => {
    const slotId = durableChat();
    queueSend(slotId, { query: 'a' });
    queueSend(slotId, { query: 'b' });
    requeueFirst(slotId, queueOf(slot(slotId))[0], 'Not allowed.');
    expect(sendQueuedNow(slotId, idOf(slotId, 'a'))).toBe(false);
    expect(sendQueuedNow(slotId, 'gone')).toBe(false);
    useChatStore.getState().updateSlot(slotId, { stopping: true });
    expect(sendQueuedNow(slotId, idOf(slotId, 'b'))).toBe(false);
    expect(steer.calls).toEqual([]);
  });

  it('waits for the stream: with the queue running it sends the next turn after a task that took nothing', async () => {
    const slotId = durableChat();
    queueSend(slotId, { query: 'a' });
    steer.outcome = { status: 'not_active' };
    const { rerender } = renderHook(() => useSendWhenFree(slotId));
    sendQueuedNow(slotId, idOf(slotId, 'a'));
    await settle();
    expect(run.streamed).toEqual([]);
    stopSettles(slotId);
    rerender();
    expect(run.streamed).toEqual(['a']);
  });
});

describe('sendFirstQueuedNow (the shortcut)', () => {
  it('sends the first queued question into the running task', async () => {
    const slotId = durableChat();
    for (const query of ['a', 'b']) queueSend(slotId, { query });
    expect(sendFirstQueuedNow(slotId)).toBe(true);
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(steer.calls.map((c) => c.query)).toEqual(['a']);
    expect(queries(slotId)).toEqual(['b']);
  });

  it('does nothing with an empty queue, a classic answer, or a refused question first', () => {
    const slotId = durableChat();
    expect(sendFirstQueuedNow(slotId)).toBe(false);
    queueSend(slotId, { query: 'a' });
    requeueFirst(slotId, queueOf(slot(slotId))[0], 'Not allowed.');
    expect(sendFirstQueuedNow(slotId)).toBe(false);
    const classic = streamingChat('conv-2');
    queueSend(classic, { query: 'x' });
    expect(sendFirstQueuedNow(classic)).toBe(false);
    expect(steer.calls).toEqual([]);
    expect(run.cancelled).toEqual([]);
  });

  it('does nothing for a slot that does not exist', () => {
    expect(sendFirstQueuedNow('no-such-slot')).toBe(false);
  });
});
