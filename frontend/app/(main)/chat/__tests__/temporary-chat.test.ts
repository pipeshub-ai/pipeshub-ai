import { describe, it, expect, beforeEach, vi } from 'vitest';
import { useChatStore } from '../store';
import { ChatApi } from '../api';
import { apiClient, streamSSERequest } from '@/lib/api';
import type { StreamChatRequest } from '../types';
import {
  clearTemporaryChatPurgePending,
  clearTemporaryChatSession,
  closedTemporaryChats,
  markTemporaryChatPurgePending,
  readTemporaryChatSession,
  writeTemporaryChatSession,
  leavesTemporaryChat,
} from '../utils/temporary-chat-session';

vi.mock('@/lib/api', () => ({
  apiClient: {
    get: vi.fn(),
    post: vi.fn(),
    put: vi.fn(),
    patch: vi.fn(),
    delete: vi.fn(),
  },
  streamSSERequest: vi.fn(),
}));

describe('temporary chat store and API', () => {
  beforeEach(() => {
    useChatStore.setState({
      slots: {},
      activeSlotId: null,
      pendingConversations: {},
    } as never);
    vi.mocked(apiClient.delete).mockReset();
    vi.mocked(streamSSERequest).mockReset();
  });

  it('locks the toggle after a message is present', () => {
    const slotId = useChatStore.getState().createSlot(null);
    useChatStore.getState().setTemporaryChat(slotId, true);
    expect(useChatStore.getState().slots[slotId].isTemporaryChat).toBe(true);

    useChatStore.getState().updateSlot(slotId, {
      messages: [{ id: 'm1', role: 'user', content: 'hi' } as never],
    });
    useChatStore.getState().setTemporaryChat(slotId, false);
    expect(useChatStore.getState().slots[slotId].isTemporaryChat).toBe(true);
  });

  it('streamMessage sends temporary on a new chat only', async () => {
    vi.mocked(streamSSERequest).mockResolvedValue(undefined);
    const request: StreamChatRequest = {
      query: 'hello',
      modelKey: 'k',
      modelName: 'n',
      modelFriendlyName: 'f',
      chatMode: 'quick',
      filters: { apps: [], kb: [] },
      temporary: true,
    };

    await ChatApi.streamMessage(request, {} as never);

    expect(streamSSERequest).toHaveBeenCalledOnce();
    const [, payload] = vi.mocked(streamSSERequest).mock.calls[0];
    expect(payload).toMatchObject({ query: 'hello', temporary: true });
    expect(payload).not.toHaveProperty('conversationId');
  });

  it('purgeTemporaryConversation hits the hard-delete route', async () => {
    vi.mocked(apiClient.delete).mockResolvedValue({} as never);
    await ChatApi.purgeTemporaryConversation('abc123');
    expect(apiClient.delete).toHaveBeenCalledWith(
      '/api/v1/conversations/abc123/temporary',
      { suppressErrorToast: true },
    );
  });

  it('a running temporary chat gets no row in Your chats, though a normal one does', () => {
    const store = useChatStore.getState();
    const temporary = store.createSlot(null);
    store.setTemporaryChat(temporary, true);
    const normal = store.createSlot(null);

    useChatStore.getState().connectNewConversation(temporary, 'conv-temp', 'Temporary chat');
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual([]);

    useChatStore.getState().connectNewConversation(normal, 'conv-normal', 'Hello');
    expect(useChatStore.getState().conversations.map((c) => c.id)).toEqual(['conv-normal']);
  });

  it('a new slot is a normal chat until the toggle is on', () => {
    const slotId = useChatStore.getState().createSlot(null);
    expect(useChatStore.getState().slots[slotId].isTemporaryChat).toBe(false);
    expect(useChatStore.getState().slots[slotId].isTemp).toBe(true);
  });

  it('keeps a temporary chat id in sessionStorage across refresh', () => {
    sessionStorage.clear();
    writeTemporaryChatSession(null);
    expect(readTemporaryChatSession()).toEqual({ conversationId: null });
    writeTemporaryChatSession('abc123');
    expect(readTemporaryChatSession()).toEqual({ conversationId: 'abc123' });
    clearTemporaryChatSession();
    expect(readTemporaryChatSession()).toBeNull();
  });

  it('purges when leaving a temporary chat for another conversation or scoped new chat', () => {
    expect(
      leavesTemporaryChat({
        leavingIsTemporary: true,
        leavingStarted: true,
        leavingConvId: 'temp-1',
        conversationId: 'other',
        scopedNewChat: false,
      }),
    ).toBe(true);
    expect(
      leavesTemporaryChat({
        leavingIsTemporary: true,
        leavingStarted: true,
        leavingConvId: 'temp-1',
        conversationId: null,
        scopedNewChat: true,
      }),
    ).toBe(true);
  });

  it('does not purge a temporary chat on refresh of the same /chat/ URL', () => {
    expect(
      leavesTemporaryChat({
        leavingIsTemporary: true,
        leavingStarted: true,
        leavingConvId: 'temp-1',
        conversationId: null,
        scopedNewChat: false,
      }),
    ).toBe(false);
    expect(
      leavesTemporaryChat({
        leavingIsTemporary: false,
        leavingStarted: true,
        leavingConvId: 'regular-1',
        conversationId: 'other',
        scopedNewChat: false,
      }),
    ).toBe(false);
  });

  it('counts a started chat whose id is still on the way, and not one nothing was sent in', () => {
    const leave = { leavingIsTemporary: true, leavingConvId: null, conversationId: 'other', scopedNewChat: false };
    expect(leavesTemporaryChat({ ...leave, leavingStarted: true })).toBe(true);
    expect(leavesTemporaryChat({ ...leave, leavingStarted: false })).toBe(false);
  });

  it('cancels a pending tab-close purge when the same tab refreshes', () => {
    sessionStorage.clear();
    localStorage.clear();
    writeTemporaryChatSession('temp-1');
    markTemporaryChatPurgePending('temp-1');
    expect(closedTemporaryChats()).toEqual([]);
    expect(readTemporaryChatSession()).toEqual({ conversationId: 'temp-1' });
  });

  it('returns a pending purge id after the tab session is gone', () => {
    sessionStorage.clear();
    localStorage.clear();
    markTemporaryChatPurgePending('temp-1');
    clearTemporaryChatSession();
    expect(closedTemporaryChats()).toEqual(['temp-1']);
    expect(closedTemporaryChats(), 'until the server has deleted it').toEqual(['temp-1']);
  });

  it('keeps a marker per chat so a second tab does not overwrite the first', () => {
    sessionStorage.clear();
    localStorage.clear();
    markTemporaryChatPurgePending('temp-a');
    markTemporaryChatPurgePending('temp-b');
    markTemporaryChatPurgePending('temp-b');
    expect(closedTemporaryChats()).toEqual(['temp-a', 'temp-b']);
  });

  it('cancels only the chat of this tab and returns the others', () => {
    sessionStorage.clear();
    localStorage.clear();
    writeTemporaryChatSession('temp-a');
    markTemporaryChatPurgePending('temp-a');
    markTemporaryChatPurgePending('temp-b');
    expect(closedTemporaryChats()).toEqual(['temp-b']);
  });

  it('clears one marker and leaves the rest', () => {
    localStorage.clear();
    markTemporaryChatPurgePending('temp-a');
    markTemporaryChatPurgePending('temp-b');
    clearTemporaryChatPurgePending('temp-a');
    expect(closedTemporaryChats()).toEqual(['temp-b']);
  });

  it('reads the single-object marker older builds wrote and ignores garbage', () => {
    sessionStorage.clear();
    localStorage.setItem(
      'pipeshub-temporary-chat-pending-purge',
      JSON.stringify({ conversationId: 'temp-old', ts: 1 }),
    );
    expect(closedTemporaryChats()).toEqual(['temp-old']);
    localStorage.setItem('pipeshub-temporary-chat-pending-purge', '{not json');
    expect(closedTemporaryChats()).toEqual([]);
  });
});
