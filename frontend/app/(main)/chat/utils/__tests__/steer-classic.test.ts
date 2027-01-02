/**
 * A question queued while a classic answer streams is offered to it and read before its next model call. It stays
 * queued until the answer says it read it, so one that is not read is still sent after the answer, as before.
 */
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import '@/lib/__tests__/test-i18n';

installMemoryStorage();

const api = vi.hoisted(() => ({
  calls: [] as Array<{ conv: string; run: string; id: string; text: string }>,
  reply: { status: 'accepted' } as { status: string },
  fail: false,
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
vi.mock('@/app/(main)/chat/api', async (importOriginal) => {
  const original = await importOriginal<typeof import('@/app/(main)/chat/api')>();
  return {
    ...original,
    ChatApi: {
      ...original.ChatApi,
      steerStream: (conv: string, run: string, id: string, text: string) => {
        api.calls.push({ conv, run, id, text });
        return api.fail ? Promise.reject(new Error('down')) : Promise.resolve(api.reply);
      },
    },
  };
});

const { defaultChatExtension, defaultChatSlots } = await import('../../chat-extension');
config.chatExtension = defaultChatExtension;
config.chatSlots = defaultChatSlots;
const { useChatStore } = await import('@/app/(main)/chat/store');
const { queueOf, queueSend } = await import('../queued-send');
const { canSteerClassic, offerQueuedToRunningAnswer, steerRead, steerReadIds } = await import('../steer-classic');

const initial = useChatStore.getState();

function classicRun(patch: Record<string, unknown> = {}) {
  const store = useChatStore.getState();
  const slotId = store.createSlot('conv-1');
  store.updateSlot(slotId, { isInitialized: true, isStreaming: true, runId: `run-${slotId}`, ...patch });
  store.setActiveSlot(slotId);
  return slotId;
}
const slotOf = (slotId: string) => useChatStore.getState().slots[slotId];
const queries = (slotId: string) => queueOf(useChatStore.getState().slots[slotId]).map((q) => q.query);

beforeEach(() => {
  api.calls.length = 0;
  api.reply = { status: 'accepted' };
  api.fail = false;
  window.sessionStorage.clear();
  useChatStore.setState({ ...initial, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
});

describe('canSteerClassic', () => {
  it('is a streaming classic answer of a real conversation with a run id', () => {
    expect(canSteerClassic(slotOf(classicRun()))).toBe(true);
  });

  it('is also a new chat whose first answer streams: the server has its id before the slot drops isTemp', () => {
    expect(canSteerClassic(slotOf(classicRun({ isTemp: true })))).toBe(true);
  });

  it.each([
    ['no answer is running', { isStreaming: false }],
    ['it is being stopped', { stopping: true }],
    ['it is a durable run, which steers its own way', { durableRun: { agentId: null, sessionId: 's', runId: 'r' } }],
    ['the route is not known yet', { routePending: true }],
    ['the chat has no conversation yet', { convId: null }],
    ['it is a temporary (incognito) chat', { isTemporaryChat: true }],
    ['it is an agent chat', { threadAgentId: 'agent-1' }],
    ['it regenerates an answer', { regenerateMessageId: 'msg-1' }],
    ['it has no run id', { runId: null }],
  ])('is not when %s', (_name, patch) => {
    expect(canSteerClassic(slotOf(classicRun(patch)))).toBe(false);
  });
});

describe('offerQueuedToRunningAnswer', () => {
  it('hands each plain question to the run in order, and keeps it queued until the answer reads it', async () => {
    const slotId = classicRun();
    queueSend(slotId, { query: 'first' });
    queueSend(slotId, { query: 'second' });

    await offerQueuedToRunningAnswer(slotId);

    expect(api.calls.map((c) => c.text)).toEqual(['first', 'second']);
    expect(api.calls[0]).toMatchObject({ conv: 'conv-1', run: `run-${slotId}` });
    expect(queries(slotId)).toEqual(['first', 'second']);
  });

  it('offers a question once per answer, not again when the queue changes', async () => {
    const slotId = classicRun();
    queueSend(slotId, { query: 'first' });
    await offerQueuedToRunningAnswer(slotId);
    queueSend(slotId, { query: 'second' });
    await offerQueuedToRunningAnswer(slotId);

    expect(api.calls.map((c) => c.text)).toEqual(['first', 'second']);
  });

  it('offers what the last answer did not read to the next answer', async () => {
    const slotId = classicRun({ runId: 'run-a' });
    queueSend(slotId, { query: 'first' });
    await offerQueuedToRunningAnswer(slotId);
    useChatStore.getState().updateSlot(slotId, { runId: 'run-b' });
    await offerQueuedToRunningAnswer(slotId);

    expect(api.calls.map((c) => c.run)).toEqual(['run-a', 'run-b']);
  });

  it('stops at a refusal, so a later question never overtakes the one ahead', async () => {
    api.reply = { status: 'not_active' };
    const slotId = classicRun();
    queueSend(slotId, { query: 'first' });
    queueSend(slotId, { query: 'second' });

    await offerQueuedToRunningAnswer(slotId);

    expect(api.calls.map((c) => c.text)).toEqual(['first']);
    expect(queries(slotId)).toEqual(['first', 'second']);
  });

  it('leaves the question queued when the call fails', async () => {
    api.fail = true;
    const slotId = classicRun();
    queueSend(slotId, { query: 'first' });

    await expect(offerQueuedToRunningAnswer(slotId)).resolves.toBeUndefined();
    expect(queries(slotId)).toEqual(['first']);
  });

  it('keeps a question that needs a new turn queued: files, a /command, @sources', async () => {
    const slotId = classicRun();
    queueSend(slotId, { query: '/summarize' });
    await offerQueuedToRunningAnswer(slotId);
    expect(api.calls).toEqual([]);

    const withFile = classicRun();
    queueSend(withFile, {
      query: 'with file',
      attachments: [{ recordId: 'r', recordName: 'a.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v' }],
    });
    await offerQueuedToRunningAnswer(withFile);
    expect(api.calls).toEqual([]);
  });

  it('offers nothing to an answer that cannot read midway', async () => {
    const slotId = classicRun({ durableRun: { agentId: null, sessionId: 's', runId: 'r' } });
    queueSend(slotId, { query: 'first' });
    await offerQueuedToRunningAnswer(slotId);
    expect(api.calls).toEqual([]);
  });
});

describe('steerRead', () => {
  it('takes the questions the answer read out of the queue and leaves the others', () => {
    const slotId = classicRun();
    queueSend(slotId, { query: 'first' });
    queueSend(slotId, { query: 'second' });
    const [first] = queueOf(useChatStore.getState().slots[slotId]);

    steerRead(slotId, [first.clientMessageId, 'unknown-id']);

    expect(queries(slotId)).toEqual(['second']);
  });

  it('reads the ids of the event and ignores a malformed one', () => {
    expect(steerReadIds({ ids: ['a', 'b'] })).toEqual(['a', 'b']);
    expect(steerReadIds({ ids: ['a', 2, null] })).toEqual(['a']);
    expect(steerReadIds(null)).toEqual([]);
    expect(steerReadIds({ ids: 'a' })).toEqual([]);
  });
});

describe('a question offered to the running answer', () => {
  it('shows as sent at once, and is free again when the answer does not take it', async () => {
    const slotId = classicRun();
    queueSend(slotId, { query: 'and this?' });
    api.reply = { status: 'not_active' };
    const pending = offerQueuedToRunningAnswer(slotId);
    expect(queueOf(slotOf(slotId))[0].steering).toBe(true);
    await pending;
    expect(queueOf(slotOf(slotId))[0].steering).toBeUndefined();
  });

  it('is free again when the request fails', async () => {
    const slotId = classicRun();
    queueSend(slotId, { query: 'and this?' });
    api.fail = true;
    await offerQueuedToRunningAnswer(slotId);
    expect(queueOf(slotOf(slotId))[0].steering).toBeUndefined();
  });
});
