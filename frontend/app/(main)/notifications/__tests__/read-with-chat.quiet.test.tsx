/**
 * The notices a chat's opening reads are read in the background: a failing notifications route says nothing, through
 * the real API client and its toasts.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { AxiosError, AxiosHeaders, type InternalAxiosRequestConfig } from 'axios';

vi.mock('next/navigation', () => ({ usePathname: () => '/chat/' }));

import { apiClient } from '@/lib/api';
import { useToastStore } from '@/lib/store/toast-store';
import { useChatStore } from '@/chat/store';
import { useNotificationStore } from '../store';
import { useReadOpenedChatNotices } from '../read-with-chat';

/** The requests the client sent, and the path whose answer is a 500. */
const asked: string[] = [];
let failing = '';
const realAdapter = apiClient.defaults.adapter;

beforeEach(() => {
  asked.length = 0;
  apiClient.defaults.adapter = async (config: InternalAxiosRequestConfig) => {
    const url = config.url ?? '';
    asked.push(`${config.method} ${url.split('?')[0]}`);
    const answer = (status: number, data: unknown) => ({ data, status, statusText: '', headers: new AxiosHeaders(), config });
    if (url.includes(failing)) {
      throw new AxiosError('failed', 'ERR_BAD_RESPONSE', config, {}, answer(500, {}));
    }
    const notice = { _id: 'n1', type: 'chatShared', payload: { conversationId: 'c1' }, status: 'unread' };
    return answer(200, url.includes('?') ? { notifications: [notice] } : { notification: notice });
  };
  useToastStore.setState({ toasts: [] });
  useNotificationStore.setState({ notifications: [], unreadCount: 1, statsLoaded: false });
});
afterEach(() => {
  cleanup();
  apiClient.defaults.adapter = realAdapter;
  useChatStore.setState({ activeSlotId: null, slots: {} } as never);
});

describe('a failing notifications route while a chat opens', () => {
  it.each([
    ['the list', '?', 'get /api/v1/notifications'],
    ['marking read', '/read', 'patch /api/v1/notifications/n1/read'],
    ['the counts', '/stats', 'get /api/v1/notifications/stats'],
  ])('%s answers 500: no toast', async (_label, path, request) => {
    failing = path;
    renderHook(() => useReadOpenedChatNotices());
    act(() => useChatStore.setState({ activeSlotId: 's1', slots: { s1: { convId: 'c1', hasLoaded: true } } } as never));
    await waitFor(() => expect(asked).toContain(request));
    await act(() => new Promise((r) => setTimeout(r, 30)));
    expect(useToastStore.getState().toasts).toEqual([]);
  });
});
