/**
 * The questions queue with the default chat extension: a question asked while this tab's answer streams waits its
 * turn, first in first out, up to ten; each can be edited back into the box, removed, retried or cleared; the tab keeps
 * a copy across a reload; deleting or archiving the chat drops it.
 */
import { useEffect, useState } from 'react';
import { describe, it, expect, beforeEach, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import '@/lib/__tests__/test-i18n';

installMemoryStorage();

const streamed = vi.hoisted(() => ({
  calls: [] as Array<{ slotId: string; query: string; request: Record<string, unknown> }>,
  /** Set once the store is loaded: the mock can't import it (the store loads streaming). */
  started: (_slotId: string) => {},
}));

// The default extension, read once loaded: importing it from the factory would load the chat modules against the real
// `@/config` instead of this one.
const config = vi.hoisted(() => ({ chatExtension: null as unknown, chatSlots: null as unknown }));
const auth = vi.hoisted(() => ({ user: null as { id: string } | null }));
vi.mock('@/config', () => ({
  useAuthStore: { getState: () => auth },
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
  // As the real one does before its first await: the slot is streaming at once.
  streamMessageForSlot: (slotId: string, query: string, request: Record<string, unknown>) => {
    streamed.calls.push({ slotId, query, request });
    streamed.started(slotId);
    return Promise.resolve();
  },
}));
vi.mock('@/app/(main)/chat/runtime', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/app/(main)/chat/runtime')>()),
  buildStreamChatRequestForSlot: (_slotId: string, query: string) => ({ query }),
}));

const { useChatStore } = await import('@/app/(main)/chat/store');
streamed.started = (slotId) => useChatStore.getState().updateSlot(slotId, { isStreaming: true });
const { MAX_SLOTS } = await import('@/app/(main)/chat/types');
const { clearSessionCache } = await import('@/lib/api/session-cache');
const { useToastStore } = await import('@/lib/store/toast-store');
const { defaultChatExtension, defaultChatSlots } = await import('../../chat-extension');
config.chatExtension = defaultChatExtension;
config.chatSlots = defaultChatSlots;
const { queueMayGo, sendNextQueued } = await import('../send-when-free');
const {
  MAX_QUEUED_SENDS,
  clearQueue,
  dropQueuedFor,
  editQueued,
  giveBackText,
  giveBackWithFiles,
  heldSendsOf,
  keepHeldQuestion,
  keepHeldSends,
  leaveForBox,
  queueForReturn,
  queueOf,
  queueSend,
  queuedItem,
  removeQueued,
  requeueFirst,
  retryQueued,
  shouldQueueSend,
  takeFirst,
} = await import('../queued-send');
const { useSendWhenFree } = await import('../../hooks/use-send-when-free');
const { useGiveBack, useQueuedSendComposer } = await import('../../hooks/use-queued-send-composer');

const initialState = useChatStore.getState();
const FILE = { recordId: 'r1', recordName: 'q3.pdf', mimeType: 'application/pdf', extension: 'pdf', virtualRecordId: 'v1' };

/** A chat of yours whose answer is streaming. */
function streamingChat(convId = 'conv-1') {
  const slotId = useChatStore.getState().createSlot(convId);
  useChatStore.getState().updateSlot(slotId, { isInitialized: true, isOwner: true, isStreaming: true });
  useChatStore.setState({ activeSlotId: slotId });
  return slotId;
}

const slot = (id: string) => useChatStore.getState().slots[id];
const queries = (id: string) => queueOf(slot(id)).map((q) => q.query);
const answerEnds = (id: string) => useChatStore.getState().updateSlot(id, { isStreaming: false });

beforeEach(() => {
  streamed.calls.length = 0;
  window.sessionStorage.clear();
  useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null, pendingConversations: {}, conversations: [] });
  useToastStore.setState({ toasts: [] });
});

describe('when a question waits', () => {
  it('waits while your answer streams, not once it has stopped or ended', () => {
    const slotId = streamingChat();
    expect(shouldQueueSend(slot(slotId))).toBe(true);
    useChatStore.getState().updateSlot(slotId, { stopping: true });
    expect(shouldQueueSend(slot(slotId))).toBe(false);
    useChatStore.getState().updateSlot(slotId, { isStreaming: false, stopping: false });
    expect(shouldQueueSend(slot(slotId))).toBe(false);
    expect(shouldQueueSend(undefined)).toBe(false);
  });

  it('goes behind questions already waiting, even with nothing running', () => {
    const slotId = streamingChat();
    queueSend(slotId, { query: 'first' });
    answerEnds(slotId);
    requeueFirst(slotId, queueOf(slot(slotId))[0], 'Refused.');
    expect(shouldQueueSend(slot(slotId))).toBe(true);
  });

  it('never in a chat shared with you to read: it has no box, and nothing it held comes back', () => {
    const slotId = streamingChat();
    useChatStore.getState().updateSlot(slotId, { isOwner: false });
    expect(shouldQueueSend(slot(slotId))).toBe(false);
    expect(renderHook(() => defaultChatSlots.useChatAccess(slotId)).result.current.showComposer).toBe(false);
    keepHeldSends('conv-1', [{ query: 'kept', clientMessageId: 'c-1', queuedAt: 1 }]);
    renderHook(() => useSendWhenFree(slotId));
    expect(queueOf(slot(slotId))).toEqual([]);
  });
});

describe('the queue', () => {
  it('keeps questions in the order asked, with their files, each with its own id', () => {
    const slotId = streamingChat();
    expect(queueSend(slotId, { query: 'one', attachments: [FILE] })).toBe(true);
    expect(queueSend(slotId, { query: 'two', attachments: [] })).toBe(true);
    const [first, second] = queueOf(slot(slotId));
    expect(queries(slotId)).toEqual(['one', 'two']);
    expect(first.attachments).toEqual([FILE]);
    expect(second).not.toHaveProperty('attachments');
    expect(first.clientMessageId).not.toBe(second.clientMessageId);
  });

  it(`takes ${MAX_QUEUED_SENDS} at most; one more goes back to the box with a toast`, () => {
    const slotId = streamingChat();
    for (let i = 0; i < MAX_QUEUED_SENDS; i += 1) expect(queueSend(slotId, { query: `q ${i}` })).toBe(true);
    expect(queueSend(slotId, { query: 'one too many' })).toBe(false);
    expect(queueOf(slot(slotId))).toHaveLength(MAX_QUEUED_SENDS);
    expect(slot(slotId).composerRestore).toBe('one too many');
    expect(useToastStore.getState().toasts.map((t) => t.title)).toContain(
      `You can queue up to ${MAX_QUEUED_SENDS} messages. Wait for one to be sent, or remove one.`,
    );
  });

  it('removes one, clears all, and edits one back into the box', () => {
    const slotId = streamingChat();
    ['a', 'b', 'c'].forEach((query) => queueSend(slotId, { query }));
    const [a, b] = queueOf(slot(slotId));
    removeQueued(slotId, a.clientMessageId);
    expect(queries(slotId)).toEqual(['b', 'c']);
    editQueued(slotId, b.clientMessageId);
    expect(queries(slotId)).toEqual(['c']);
    expect(slot(slotId).composerRestore).toBe('b');
    clearQueue(slotId);
    expect(queueOf(slot(slotId))).toEqual([]);
  });

  it('waits on a refused question until it is retried', () => {
    const slotId = streamingChat();
    queueSend(slotId, { query: 'refused' });
    queueSend(slotId, { query: 'behind it' });
    answerEnds(slotId);
    requeueFirst(slotId, queueOf(slot(slotId))[0], 'PipesHub is busy right now.');
    expect(queueOf(slot(slotId))[0]).toMatchObject({ query: 'refused', failed: 'PipesHub is busy right now.' });
    expect(queueMayGo(slot(slotId))).toBe(false);
    expect(sendNextQueued(slotId)).toBe(false);

    retryQueued(slotId, queueOf(slot(slotId))[0].clientMessageId);
    expect(queueOf(slot(slotId))[0]).not.toHaveProperty('failed');
    expect(sendNextQueued(slotId)).toBe(true);
    expect(streamed.calls.map((c) => c.query)).toEqual(['refused']);
  });
});

describe('a question the setup card lets go of', () => {
  it('waits first in line with its files and sources, even when the queue is full', () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    for (let i = 0; i < MAX_QUEUED_SENDS; i += 1) queueSend(slotId, { query: `q ${i}` });

    const attachments = [{ recordId: 'r-1' }] as never;
    keepHeldQuestion({ slotId, question: 'held', attachments, mentionIds: ['kb-1'] });

    expect(queueOf(slot(slotId))).toHaveLength(MAX_QUEUED_SENDS + 1);
    expect(queueOf(slot(slotId))[0]).toMatchObject({ query: 'held', attachments, mentionIds: ['kb-1'] });
    expect(queueOf(slot(slotId))[0].failed).toBeTruthy();
    expect(heldSendsOf('conv-1')).toHaveLength(MAX_QUEUED_SENDS + 1);
  });
});

describe('given back while another chat is in front', () => {
  it('a question with files is in the copy the tab keeps', () => {
    const slotId = streamingChat();
    useChatStore.setState({ activeSlotId: useChatStore.getState().createSlot('conv-other') });
    giveBackWithFiles(slotId, { query: 'mine', attachments: [FILE] }, 'Not sent.');
    expect(heldSendsOf('conv-1')).toMatchObject([{ query: 'mine', attachments: [FILE], failed: 'Not sent.' }]);
    expect(heldSendsOf('conv-other')).toEqual([]);
  });
});

describe('sending what waits', () => {
  it('sends the next question only once the answer ahead of it has ended, one at a time, in order', () => {
    const slotId = streamingChat();
    queueSend(slotId, { query: 'first', attachments: [FILE], requestExtras: { extraField: ['a'] } });
    queueSend(slotId, { query: 'second' });
    renderHook(() => useSendWhenFree(slotId));
    expect(streamed.calls).toHaveLength(0);

    act(() => answerEnds(slotId));
    expect(streamed.calls.map((c) => c.query)).toEqual(['first']);
    // It goes out with the request fields it was queued with, whatever the chat shown has by then.
    expect(streamed.calls[0].request).toEqual({ query: 'first', attachments: [FILE], requestExtras: { extraField: ['a'] } });
    expect(queries(slotId)).toEqual(['second']);

    act(() => answerEnds(slotId));
    expect(streamed.calls.map((c) => c.query)).toEqual(['first', 'second']);
    // One queued without them reads them when it goes, as before.
    expect(streamed.calls[1].request).not.toHaveProperty('requestExtras');
    expect(queueOf(slot(slotId))).toEqual([]);
  });

  it('holds while a run left from before a reload is still writing the chat', () => {
    const slotId = streamingChat();
    queueSend(slotId, { query: 'later' });
    useChatStore.getState().updateSlot(slotId, { isStreaming: false, remoteRunInProgress: true });
    expect(queueMayGo(slot(slotId))).toBe(false);
  });
});

describe('a question whose chat is not the open one by the time it may go', () => {
  it('waits in its own chat, kept by the tab, and goes once the reader is back there', () => {
    const slotId = streamingChat();
    const waitThere = queueForReturn(slotId, queuedItem({ query: '/triage INC-1', requestExtras: { extraField: ['a'] } }));
    answerEnds(slotId);
    streamingChat('conv-2');

    waitThere();
    expect(streamed.calls).toEqual([]);
    expect(queries(slotId)).toEqual(['/triage INC-1']);
    // No page of that chat is there to keep it: a reload now must not lose it.
    expect(heldSendsOf('conv-1').map((q) => q.query)).toEqual(['/triage INC-1']);

    renderHook(() => useSendWhenFree(slotId));
    expect(streamed.calls).toEqual([{ slotId, query: '/triage INC-1', request: { query: '/triage INC-1', requestExtras: { extraField: ['a'] } } }]);
    expect(queueOf(slot(slotId))).toEqual([]);
  });

  it('one that failed waits for Retry with its reason, whatever waits already', () => {
    const slotId = streamingChat();
    answerEnds(slotId);
    queueForReturn(slotId, queuedItem({ query: 'with a file', attachments: [FILE] }))('Refused.');
    renderHook(() => useSendWhenFree(slotId));
    expect(streamed.calls).toEqual([]);
    expect(queueOf(slot(slotId))[0]).toMatchObject({ query: 'with a file', attachments: [FILE], failed: 'Refused.' });

    act(() => retryQueued(slotId, queueOf(slot(slotId))[0].clientMessageId));
    expect(streamed.calls.map((c) => c.query)).toEqual(['with a file']);
  });

  it('is not lost in a full queue, nor is any of several once the tab reloads', () => {
    const slotId = streamingChat();
    const waitThere = ['a', 'b', 'c'].map((query) => queueForReturn(slotId, queuedItem({ query })));
    for (let i = 0; i < MAX_QUEUED_SENDS; i += 1) queueSend(slotId, { query: `q${i}` });
    streamingChat('conv-2');
    waitThere.forEach((wait) => wait());
    const all = queries(slotId);
    expect(all).toHaveLength(MAX_QUEUED_SENDS + 3);
    expect(all.slice(-3)).toEqual(['a', 'b', 'c']);

    useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null });
    const after = streamingChat();
    renderHook(() => useSendWhenFree(after));
    expect(queries(after)).toEqual(all);
    expect(heldSendsOf('conv-1').map((q) => q.query)).toEqual(all);
  });

  /** conv-1 with one question waiting and one message on its way back, then dropped to make room for other chats. */
  const droppedForRoom = () => {
    const slotId = streamingChat();
    queueSend(slotId, { query: 'waits already' });
    keepHeldSends('conv-1', queueOf(slot(slotId)));
    const waitThere = queueForReturn(slotId, queuedItem({ query: '/triage INC-1', attachments: [FILE] }));
    answerEnds(slotId);
    for (let i = 0; i < MAX_SLOTS; i += 1) streamingChat(`other-${i}`);
    expect(slot(slotId)).toBeUndefined();
    return waitThere;
  };

  it('is there when its chat, dropped to make room for others, is opened again', () => {
    droppedForRoom()('Refused.');
    const again = streamingChat();
    renderHook(() => useSendWhenFree(again));
    expect(queueOf(slot(again))).toMatchObject([
      { query: 'waits already' },
      { query: '/triage INC-1', attachments: [FILE], failed: 'Refused.' },
    ]);
  });

  it.each([true, false])('joins what waits in its chat when that is open again by then (loaded: %s)', (loaded) => {
    const waitThere = droppedForRoom();
    const again = streamingChat();
    useChatStore.getState().updateSlot(again, { isInitialized: loaded });
    renderHook(() => useSendWhenFree(again));
    act(() => waitThere());
    act(() => useChatStore.getState().updateSlot(again, { isInitialized: true }));
    expect(queries(again)).toEqual(['waits already', '/triage INC-1']);
    expect(heldSendsOf('conv-1').map((q) => q.query)).toEqual(['waits already', '/triage INC-1']);
  });

  it('never comes back to a chat deleted or archived meanwhile; one written there after does, even in the same moment', () => {
    const now = vi.spyOn(Date, 'now').mockReturnValue(1000);
    const slotId = streamingChat();
    const written = queueForReturn(slotId, queuedItem({ query: 'before' }));
    const dropped = droppedForRoom();
    dropQueuedFor('conv-1');
    written();
    dropped();
    expect(heldSendsOf('conv-1')).toEqual([]);

    const again = streamingChat();
    written();
    queueForReturn(again, queuedItem({ query: 'after' }))();
    expect(queries(again)).toEqual(['after']);
    now.mockRestore();
  });

  it.each(['sent', 'removed'])('does not bring back a question %s just before, which the page has not told the tab yet', (how) => {
    const slotId = streamingChat();
    renderHook(() => useSendWhenFree(slotId));
    act(() => void queueSend(slotId, { query: 'gone' }));
    const waitThere = queueForReturn(slotId, queuedItem({ query: 'waits' }));
    act(() => {
      if (how === 'sent') takeFirst(slotId);
      else removeQueued(slotId, queueOf(slot(slotId))[0].clientMessageId);
      waitThere();
    });
    expect(queries(slotId)).toEqual(['waits']);
    expect(heldSendsOf('conv-1').map((q) => q.query)).toEqual(['waits']);
  });

  it('is gone with the session it was written in: the next person in this tab never sends it', () => {
    const waitThere = queueForReturn(streamingChat(), queuedItem({ query: 'mine' }));
    clearSessionCache();
    const theirs = streamingChat();
    waitThere();
    expect(queries(theirs)).toEqual([]);
    expect(heldSendsOf('conv-1')).toEqual([]);
  });
});

describe('the tab keeps its queue', () => {
  it('across a reload: a new slot for the chat takes it back and sends it once free', () => {
    const before = streamingChat();
    queueSend(before, { query: 'survives' });
    const hook = renderHook(() => useSendWhenFree(before));
    expect(heldSendsOf('conv-1').map((q) => q.query)).toEqual(['survives']);
    hook.unmount();

    // The reload: a fresh store, the same tab.
    useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null });
    const after = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(after, { isInitialized: true, isOwner: true, isStreaming: true });
    renderHook(() => useSendWhenFree(after));
    expect(queries(after)).toEqual(['survives']);

    act(() => answerEnds(after));
    expect(streamed.calls.map((c) => c.query)).toEqual(['survives']);
    expect(heldSendsOf('conv-1')).toEqual([]);
  });

  it("a reload that may not restore yet keeps the tab's copy, and takes it back once it may", () => {
    keepHeldSends('conv-1', [{ query: 'survives', clientMessageId: 'c-1', queuedAt: 1 }]);
    // An extension may decide only once its settings load: until then this slot says it does not restore.
    const after = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(after, { isInitialized: true, isOwner: false, isStreaming: true });
    renderHook(() => useSendWhenFree(after));
    expect(heldSendsOf('conv-1').map((q) => q.query)).toEqual(['survives']);

    act(() => useChatStore.getState().updateSlot(after, { isOwner: true }));
    expect(queries(after)).toEqual(['survives']);
  });

  it('a reload that cuts the answer short sends nothing: the question stays queued, and the tab keeps its copy', () => {
    vi.useFakeTimers();
    const slotId = streamingChat();
    queueSend(slotId, { query: 'survives the reload' });
    renderHook(() => useSendWhenFree(slotId));
    act(() => {
      window.dispatchEvent(new Event('beforeunload'));
      answerEnds(slotId);
    });
    expect(streamed.calls).toEqual([]);
    expect(queries(slotId)).toEqual(['survives the reload']);
    expect(heldSendsOf('conv-1').map((q) => q.query)).toEqual(['survives the reload']);
    act(() => vi.advanceTimersByTime(2000));
    vi.useRealTimers();
  });

  it('for the person who queued it: the next one to sign in in this tab neither sees nor sends it', () => {
    auth.user = { id: 'ada' };
    keepHeldSends('conv-1', [{ query: 'mine', clientMessageId: 'c-1', queuedAt: 1 }]);
    auth.user = { id: 'ben' };
    expect(heldSendsOf('conv-1')).toEqual([]);
    auth.user = { id: 'ada' };
    expect(heldSendsOf('conv-1').map((q) => q.query)).toEqual(['mine']);
    auth.user = null;
  });

  it('works without storage, never throwing', () => {
    const spy = vi.spyOn(window, 'sessionStorage', 'get').mockImplementation(() => {
      throw new Error('blocked');
    });
    expect(() => keepHeldSends('conv-1', [{ query: 'x', clientMessageId: 'c', queuedAt: 1 }])).not.toThrow();
    expect(heldSendsOf('conv-1')).toEqual([]);
    spy.mockRestore();
  });

  it('drops it when the chat is deleted or archived, so it never goes out on a return', () => {
    const slotId = streamingChat();
    queueSend(slotId, { query: 'never' });
    keepHeldSends('conv-1', queueOf(slot(slotId)));
    const other = streamingChat('conv-2');
    queueSend(other, { query: 'stays' });

    dropQueuedFor('conv-1');
    expect(queueOf(slot(slotId))).toEqual([]);
    expect(heldSendsOf('conv-1')).toEqual([]);
    expect(queries(other)).toEqual(['stays']);
  });
});

describe('the box', () => {
  const openBox = (slotId: string, focused: boolean) =>
    renderHook(() => {
      const [text, setText] = useState('');
      useQueuedSendComposer(slotId, text, useGiveBack(text, setText, focused));
      return { text, setText };
    }).result;
  const giveBack = (slotId: string, composerRestore: string) => act(() => useChatStore.getState().updateSlot(slotId, { composerRestore }));

  it('takes an edited question back, and the slot knows when it holds text', () => {
    const slotId = streamingChat();
    const box = openBox(slotId, false);
    expect(slot(slotId).composerHasText).toBe(false);
    giveBack(slotId, 'edit me');
    expect(box.current.text).toBe('edit me');
    expect(slot(slotId)).toMatchObject({ composerRestore: null, composerHasText: true });
  });

  it('takes refused texts back in their order, each on a line of its own, before what was typed since', () => {
    const slotId = streamingChat();
    const box = openBox(slotId, false);
    act(() => box.current.setText('line 7'));
    for (const line of ['line 4', 'line 5', 'line 6']) giveBack(slotId, line);
    expect(box.current.text).toBe('line 4\nline 5\nline 6\nline 7');
    expect(slot(slotId).composerRestore).toBeNull();
    // Sent: what comes back now has nothing to go behind.
    act(() => box.current.setText('line 9'));
    giveBack(slotId, 'line 8');
    expect(box.current.text).toBe('line 8\nline 9');
  });

  it('begins the next line for somebody who is typing, so that nothing sticks to the text that came back', () => {
    const slotId = streamingChat();
    const box = openBox(slotId, true);
    giveBack(slotId, 'line 4');
    act(() => box.current.setText((held) => `${held}line 6`));
    expect(box.current.text).toBe('line 4\nline 6');
    giveBack(slotId, 'line 5');
    expect(box.current.text).toBe('line 4\nline 5\nline 6');
  });

  it('takes a draft that was kept in two places once', () => {
    const slotId = streamingChat();
    const box = openBox(slotId, false);
    act(() => box.current.setText('my draft'));
    giveBack(slotId, 'my draft');
    expect(box.current.text).toBe('my draft');
    giveBack(slotId, 'my draft\n\na queued question');
    expect(box.current.text).toBe('my draft\n\na queued question');
    // A longer line that only begins the same is another text.
    giveBack(slotId, 'my');
    expect(box.current.text).toBe('my\nmy draft\n\na queued question');
  });

  it.each([
    ['a question that did not go stands before it', 'did not go', 'did not go\nstored'],
    ['the same draft, which the slot kept too, stands there once', 'stored', 'stored'],
  ])('a box just put up shows the stored draft of its chat: %s', (_what, kept, shows) => {
    const slotId = streamingChat();
    useChatStore.getState().updateSlot(slotId, { composerRestore: kept });
    const { result } = renderHook(() => {
      const [text, setText] = useState('');
      // As the composer does: its stored draft comes in the same commit, before what the slot kept.
      useEffect(() => setText('stored'), []);
      useQueuedSendComposer(slotId, text, useGiveBack(text, setText, false));
      return text;
    });
    expect(result.current).toBe(shows);
    expect(slot(slotId).composerRestore).toBeNull();
  });

  it('is not free for a queued question while an earlier one is edited in it, also with its text cleared', () => {
    const slotId = streamingChat();
    const hook = renderHook(({ paused }) => useQueuedSendComposer(slotId, '', vi.fn(), undefined, paused), { initialProps: { paused: true } });
    expect(slot(slotId).composerHasText).toBe(true);
    hook.rerender({ paused: false });
    expect(slot(slotId).composerHasText).toBe(false);
  });

  it.each(['', 'first question\n'])('takes every question given back while an earlier one is edited in it, once the edit is over: %j', (held) => {
    const slotId = streamingChat();
    const giveFiles = vi.fn();
    const hook = renderHook(
      ({ paused }) => {
        const [text, setText] = useState(`${held}typed before`);
        useQueuedSendComposer(slotId, text, useGiveBack(text, setText, false), giveFiles, paused);
        return text;
      },
      { initialProps: { paused: true } },
    );
    act(() => giveBackText(slotId, 'first question'));
    act(() => leaveForBox(slotId, { query: 'second question', attachments: [FILE] }));
    act(() => giveBackText(slotId, 'third question'));
    expect(hook.result.current).toBe(`${held}typed before`);
    expect(giveFiles).not.toHaveBeenCalled();
    hook.rerender({ paused: false });
    expect(hook.result.current).toBe('first question\nsecond question\nthird question\ntyped before');
    expect(giveFiles.mock.calls).toEqual([[[FILE]]]);
    expect(slot(slotId)).toMatchObject({ composerRestore: null, composerRestoreFiles: null });
  });
});
