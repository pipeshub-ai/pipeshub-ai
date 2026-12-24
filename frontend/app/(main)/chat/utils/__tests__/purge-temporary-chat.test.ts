import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest';
import '@/lib/__tests__/test-i18n';
import { installMemoryStorage } from '@/lib/api/__tests__/sse-response';
import { ErrorType, type ProcessedError } from '@/lib/api/api-error';

installMemoryStorage();

const { useChatStore } = await import('../../store');
const { useToastStore } = await import('@/lib/store/toast-store');
const { ChatApi } = await import('../../api');
const { deleteTemporaryChat } = await import('../delete-temporary-chat');
const { closedTemporaryChats } = await import('../temporary-chat-session');

const refused = (statusCode?: number): ProcessedError => ({ type: ErrorType.SERVER_ERROR, message: 'no', statusCode });
const titles = () => useToastStore.getState().toasts.map((t) => t.title);

describe('closing a temporary chat', () => {
  const close = () => {
    const slotId = useChatStore.getState().createSlot('conv-1');
    useChatStore.getState().updateSlot(slotId, { isTemporaryChat: true });
    deleteTemporaryChat(slotId);
  };
  const purge = vi.spyOn(ChatApi, 'purgeTemporaryConversation');

  beforeEach(() => {
    localStorage.clear();
    useToastStore.getState().clearAll();
  });
  afterEach(() => purge.mockReset());

  it('says it is deleted once the server has deleted it, and keeps its mark until then', async () => {
    let done = () => {};
    purge.mockReturnValue(new Promise((resolve) => { done = () => resolve(undefined); }));
    close();
    await Promise.resolve();
    expect(titles()).toEqual([]);
    expect(closedTemporaryChats(), 'a tab closed now leaves it to the next load').toEqual(['conv-1']);
    done();
    await vi.waitFor(() => expect(titles()).toEqual(['Temporary chat deleted']));
    expect(closedTemporaryChats()).toEqual([]);
  });

  it.each([['the server failed', refused(500)], ['no answer came', refused()], ['the request broke', new Error('x')]])(
    'says so when it is not deleted (%s), and keeps its mark for the next load',
    async (_name, error) => {
      purge.mockRejectedValue(error);
      close();
      await vi.waitFor(() => expect(titles()).toEqual(["Couldn't delete the temporary chat"]));
      expect(closedTemporaryChats()).toEqual(['conv-1']);
    },
  );

  it('counts a chat the server no longer has as deleted', async () => {
    purge.mockRejectedValue(refused(404));
    close();
    await vi.waitFor(() => expect(titles()).toEqual(['Temporary chat deleted']));
    expect(closedTemporaryChats()).toEqual([]);
  });
});
