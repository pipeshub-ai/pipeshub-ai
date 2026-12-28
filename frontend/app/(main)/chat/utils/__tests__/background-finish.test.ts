/**
 * An answer that finishes while the user is looking at something else: when it
 * is announced, when it is not, and where the toast takes them.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';

installMemoryStorage();

const { useChatStore } = await import('../../store');
const { useToastStore } = await import('@/lib/store/toast-store');
const { notifyAnswerFinishedInBackground } = await import('../background-finish');
const { writeTemporaryChatSession } = await import('../temporary-chat-session');
const { deleteTemporaryChat } = await import('../delete-temporary-chat');
const { heldSendsOf, keepHeldSends, queueForReturn, queuedItem } = await import('../queued-send');
const { ChatApi } = await import('../../api');
const { chatExtension } = await import('@/config');

const initialState = useChatStore.getState();

const toasts = () => useToastStore.getState().toasts;
const unread = () => [...useChatStore.getState().unreadConversationIds];

function open(path: string) {
  window.history.replaceState(null, '', path);
}

/** A finished slot for `convId`, with another chat open unless `active` says otherwise. */
function seed(convId: string | null, overrides: Record<string, unknown> = {}, active: 'other' | 'this' | 'none' = 'other') {
  const store = useChatStore.getState();
  const slotId = store.createSlot(convId);
  const otherId = store.createSlot('conv-other');
  store.updateSlot(slotId, overrides);
  useChatStore.setState({
    activeSlotId: active === 'this' ? slotId : active === 'other' ? otherId : null,
  });
  return slotId;
}

beforeEach(() => {
  useChatStore.setState({ ...initialState, slots: {}, activeSlotId: null, conversations: [], agentConversations: [], unreadConversationIds: new Set() });
  useToastStore.getState().clearAll();
  open('/chat/');
});

afterEach(() => open('/'));

describe('an answer that finishes in a chat the user is not looking at', () => {
  it('shows a toast with the chat title that opens the chat', () => {
    useChatStore.setState({ conversations: [{ id: 'conv-1', title: 'Quarterly revenue' } as never] });
    const slotId = seed('conv-1');

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()).toHaveLength(1);
    const [t] = toasts();
    expect(t.title).toBe('Answer ready');
    expect(t.description).toBe('Quarterly revenue');
    expect(t.action).toEqual({ label: 'Open chat', href: '/chat/?conversationId=conv-1' });
  });

  it('opens the chat at the answer that finished, with its short highlight', () => {
    const slotId = seed('conv-1');

    notifyAnswerFinishedInBackground(slotId, false, 'answer-7');

    expect(toasts()[0].action?.href).toBe('/chat/?conversationId=conv-1&messageId=answer-7');
  });

  it('marks the chat unread', () => {
    const slotId = seed('conv-1');

    notifyAnswerFinishedInBackground(slotId, false);

    expect(unread()).toEqual(['conv-1']);
  });

  it('shows no description when the chat has no known title', () => {
    const slotId = seed('conv-1');

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()[0].description).toBeUndefined();
  });

  it('does not use a blank title as the description', () => {
    useChatStore.setState({ conversations: [{ id: 'conv-1', title: '   ' } as never] });
    const slotId = seed('conv-1');

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()[0].description).toBeUndefined();
  });

  it("finds the title of an agent's chat", () => {
    useChatStore.setState({ agentConversations: [{ id: 'conv-1', title: 'Agent thread' } as never] });
    const slotId = seed('conv-1', { threadAgentId: 'agent-9' });

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()[0].description).toBe('Agent thread');
  });

  it("opens an agent's chat inside that agent", () => {
    const slotId = seed('conv-1', { threadAgentId: 'agent-9' });

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()[0].action?.href).toBe('/chat/?agentId=agent-9&conversationId=conv-1');
  });

  it("opens a project's chat inside that project", () => {
    const slotId = seed('conv-1', { projectId: 'proj-3' });

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()[0].action?.href).toBe('/chat/?projectId=proj-3&conversationId=conv-1');
  });

  it('is announced when no chat is open at all', () => {
    const slotId = seed('conv-1', {}, 'none');

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()).toHaveLength(1);
    expect(unread()).toEqual(['conv-1']);
  });

  it('is announced when the chat is open but the user has left the chat area', () => {
    open('/knowledge-base/');
    const slotId = seed('conv-1', {}, 'this');

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()).toHaveLength(1);
    expect(unread()).toEqual(['conv-1']);
  });

  it('announces each chat that finishes', () => {
    notifyAnswerFinishedInBackground(seed('conv-1'), false);
    notifyAnswerFinishedInBackground(seed('conv-2'), false);

    expect(toasts().map((t) => t.action?.href).sort()).toEqual([
      '/chat/?conversationId=conv-1',
      '/chat/?conversationId=conv-2',
    ]);
    expect(unread().sort()).toEqual(['conv-1', 'conv-2']);
  });

  it('dismisses itself after a while instead of waiting to be closed', () => {
    notifyAnswerFinishedInBackground(seed('conv-1'), false);

    expect(toasts()[0].duration).toBe(8000);
  });
});

describe('an answer in a thread shown inside another chat (slot.hostOf)', () => {
  const original = chatExtension.slot.hostOf;
  afterEach(() => {
    chatExtension.slot.hostOf = original;
  });

  /** A group chat (`room-1`) open elsewhere, and its agent thread (`thread-1`, the agent's own) that just answered. */
  function threadOf(room: Record<string, unknown> = {}) {
    const store = useChatStore.getState();
    const roomSlot = store.createSlot('room-1');
    store.updateSlot(roomSlot, room);
    const threadSlot = seed('thread-1', { threadAgentId: 'agent-9' });
    chatExtension.slot.hostOf = (slot) => (slot.convId === 'thread-1' ? roomSlot : undefined);
    return threadSlot;
  }

  it('opens the group chat at the answer, never the agent chat, and marks the group chat unread', () => {
    useChatStore.setState({ conversations: [{ id: 'room-1', title: 'Launch room' } as never] });
    notifyAnswerFinishedInBackground(threadOf(), false, 'answer-7');

    expect(toasts()[0].action?.href).toBe('/chat/?conversationId=room-1&messageId=answer-7');
    expect(toasts()[0].description).toBe('Launch room');
    expect(unread()).toEqual(['room-1']);
  });

  it("opens a group chat started in an agent's chat inside that agent, the room's own", () => {
    notifyAnswerFinishedInBackground(threadOf({ threadAgentId: 'agent-1' }), false, 'answer-7');

    expect(toasts()[0].action?.href).toBe('/chat/?agentId=agent-1&conversationId=room-1&messageId=answer-7');
  });

  it("tells the extension the group chat, so the desktop notice opens it too", () => {
    const hook = vi.fn();
    const told = chatExtension.stream.onAnswerReady;
    chatExtension.stream.onAnswerReady = hook;
    try {
      notifyAnswerFinishedInBackground(threadOf(), false, 'answer-7');
    } finally {
      chatExtension.stream.onAnswerReady = told;
    }
    expect(hook).toHaveBeenCalledWith(
      expect.objectContaining({ conversationId: 'room-1', href: '/chat/?conversationId=room-1&messageId=answer-7' }),
    );
  });

  it('stays quiet when the group chat it belongs to was closed', () => {
    const threadSlot = seed('thread-1', { threadAgentId: 'agent-9' });
    chatExtension.slot.hostOf = () => 'slot-that-was-evicted';

    notifyAnswerFinishedInBackground(threadSlot, false, 'answer-7');

    expect(toasts()).toHaveLength(0);
    expect(unread()).toEqual([]);
  });
});

describe('an answer that is not announced', () => {
  it('stays quiet when the user is looking at that chat', () => {
    const slotId = seed('conv-1', {}, 'this');

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()).toHaveLength(0);
    expect(unread()).toEqual([]);
  });

  it('stays quiet when the user stopped the run', () => {
    const slotId = seed('conv-1');

    notifyAnswerFinishedInBackground(slotId, true);

    expect(toasts()).toHaveLength(0);
    expect(unread()).toEqual([]);
  });

  it('stays quiet for a chat that has no saved conversation yet', () => {
    const slotId = seed(null);

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()).toHaveLength(0);
    expect(unread()).toEqual([]);
  });

  // `null`: only its run knows the chat's id so far.
  it.each(['conv-1', null])('drops the questions a closed temporary chat still held, also from the tab storage (id: %s)', (convId) => {
    const purge = vi.spyOn(ChatApi, 'purgeTemporaryConversation').mockResolvedValue(undefined);
    const held = [{ query: 'later', clientMessageId: 'c-1', queuedAt: 1 }];
    const slotId = seed(convId, { isTemporaryChat: true, queue: held, durableRun: { sessionId: 'conv-1', runId: 'run-1' } });
    keepHeldSends('conv-1', held);
    expect(heldSendsOf('conv-1')).toHaveLength(1);
    const waitThere = queueForReturn(slotId, queuedItem({ query: 'waits for a task' }));
    deleteTemporaryChat(slotId);
    waitThere();
    expect(heldSendsOf('conv-1')).toHaveLength(0);
    purge.mockRestore();
  });

  it('stays quiet for a temporary chat the person closed, which deletes it', () => {
    const purge = vi.spyOn(ChatApi, 'purgeTemporaryConversation').mockResolvedValue(undefined);
    const slotId = seed('conv-1', { isTemporaryChat: true });
    deleteTemporaryChat(slotId);
    useToastStore.getState().clearAll();

    notifyAnswerFinishedInBackground(slotId, false, 'answer-7');

    expect(purge).toHaveBeenCalledExactlyOnceWith('conv-1');
    expect(toasts()).toHaveLength(0);
    expect(unread()).toEqual([]);
    purge.mockRestore();
  });

  // `null`: the page was left before the chat had its id, so the session entry never got it.
  it.each(['conv-1', null])('still announces a temporary chat that was only left for another page (session entry: %s)', (stored) => {
    writeTemporaryChatSession(stored);
    const slotId = seed('conv-1', { isTemporaryChat: true }, 'none');
    open('/collections/');

    notifyAnswerFinishedInBackground(slotId, false);

    expect(toasts()).toHaveLength(1);
  });

  it('stays quiet for a chat that was closed in the meantime', () => {
    notifyAnswerFinishedInBackground('slot-that-was-evicted', false);

    expect(toasts()).toHaveLength(0);
    expect(unread()).toEqual([]);
  });
});

describe('the extension hears of every answer of yours that finished (stream.onAnswerReady)', () => {
  const original = chatExtension.stream.onAnswerReady;
  const hook = vi.fn();
  beforeEach(() => {
    hook.mockReset();
    chatExtension.stream.onAnswerReady = hook;
  });
  afterEach(() => {
    chatExtension.stream.onAnswerReady = original;
  });

  it('out of view: told with inView false, the link and the title, and the shared toast still shows', () => {
    useChatStore.setState({ conversations: [{ id: 'conv-1', title: 'Quarterly revenue' } as never] });
    notifyAnswerFinishedInBackground(seed('conv-1'), false, 'answer-7');
    expect(hook).toHaveBeenCalledWith({
      conversationId: 'conv-1',
      answerId: 'answer-7',
      href: '/chat/?conversationId=conv-1&messageId=answer-7',
      inView: false,
      title: 'Quarterly revenue',
    });
    expect(toasts()).toHaveLength(1);
  });

  it('in view: told with inView true (the tab may be hidden), and no toast or dot', () => {
    notifyAnswerFinishedInBackground(seed('conv-1', {}, 'this'), false);
    expect(hook).toHaveBeenCalledWith(expect.objectContaining({ conversationId: 'conv-1', inView: true }));
    expect(toasts()).toHaveLength(0);
    expect(unread()).toEqual([]);
  });

  it('a stopped run is not told', () => {
    notifyAnswerFinishedInBackground(seed('conv-1'), true);
    expect(hook).not.toHaveBeenCalled();
  });

  it('a hook that throws still leaves the unread mark and the toast', () => {
    hook.mockImplementation(() => {
      throw new Error('extension broke');
    });
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    notifyAnswerFinishedInBackground(seed('conv-1'), false, 'answer-7');
    expect(toasts()).toHaveLength(1);
    expect(unread()).toEqual(['conv-1']);
    warn.mockRestore();
  });

  it('an async hook that rejects gets the same warning, and the unread mark and the toast stay', async () => {
    const failure = new Error('extension broke later');
    hook.mockImplementation(() => Promise.reject(failure));
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined);
    notifyAnswerFinishedInBackground(seed('conv-1'), false, 'answer-7');
    await Promise.resolve();
    await Promise.resolve();
    expect(warn).toHaveBeenCalledWith('onAnswerReady failed', failure);
    expect(toasts()).toHaveLength(1);
    expect(unread()).toEqual(['conv-1']);
    warn.mockRestore();
  });
});
