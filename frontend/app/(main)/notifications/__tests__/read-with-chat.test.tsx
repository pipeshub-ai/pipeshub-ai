import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';

let pathname = '/chat/';
vi.mock('next/navigation', () => ({ usePathname: () => pathname }));

import { notificationExtension } from '@/config';
import { useChatStore } from '@/chat/store';
import { NotificationsApi, type NotificationListItem } from '../api';
import { useNotificationStore } from '../store';
import { useReadOpenedChatNotices } from '../read-with-chat';

const row = (id: string, type: string, payload: Record<string, unknown>): NotificationListItem => ({ _id: id, type, payload, status: 'unread' });
const UNREAD = [
  row('shared', 'chatShared', { conversationId: 'c1' }),
  row('elsewhere', 'chatShared', { conversationId: 'c2' }),
  row('extra', 'extra', { chat: 'c1' }),
  row('waits', 'request', { conversationId: 'c1' }),
];

vi.spyOn(notificationExtension, 'chatReadBy').mockImplementation((n) => (n.type === 'extra' ? String(n.payload?.chat) : null));
const list = vi.spyOn(NotificationsApi, 'list');
const markRead = vi.spyOn(NotificationsApi, 'markRead');
const getStats = vi.spyOn(NotificationsApi, 'getStats');

/** The chat page on `c1`, its messages loaded or not. */
const show = (hasLoaded: boolean) =>
  act(() => useChatStore.setState({ activeSlotId: 's1', slots: { s1: { convId: 'c1', hasLoaded } } } as never));

beforeEach(() => {
  pathname = '/chat/';
  list.mockReset().mockResolvedValue({ notifications: UNREAD, cursor: null, hasMore: false });
  markRead.mockReset().mockResolvedValue(UNREAD[0]);
  getStats.mockReset().mockReturnValue(new Promise(() => {}));
  useNotificationStore.setState({ notifications: UNREAD, unreadCount: 4, readCount: 0, archivedCount: 0, statsLoaded: false });
});
afterEach(() => {
  cleanup();
  useChatStore.setState({ activeSlotId: null, slots: {} } as never);
});

describe('opening a chat reads its notices', () => {
  it('once its messages load: its own, not those of another chat or that wait on the reader, and the count drops at once', async () => {
    renderHook(() => useReadOpenedChatNotices());
    show(false);
    expect(list).not.toHaveBeenCalled();
    show(true);
    await waitFor(() => expect(markRead.mock.calls.map(([id]) => id)).toEqual(['shared', 'extra']));
    expect(list).toHaveBeenCalledWith({ status: 'unread', limit: 100 }, { suppressErrorToast: true });
    for (const call of markRead.mock.calls) expect(call[1]).toEqual({ suppressErrorToast: true });
    const { unreadCount, notifications } = useNotificationStore.getState();
    expect(unreadCount).toBe(2);
    expect(notifications.filter((n) => n.status === 'unread').map((n) => n._id)).toEqual(['elsewhere', 'waits']);
  });

  it('asks nothing with nothing unread, or while another page shows', async () => {
    useNotificationStore.getState().setStats({ unreadCount: 0, readCount: 3, archivedCount: 0 });
    useNotificationStore.setState({ notifications: [] });
    const { rerender } = renderHook(() => useReadOpenedChatNotices());
    show(true);
    pathname = '/projects/';
    useNotificationStore.setState({ unreadCount: 4 });
    rerender();
    await Promise.resolve();
    expect(list).not.toHaveBeenCalled();
  });

  it('asks nothing once the counts are read and nothing is unread, for someone with no notices at all', async () => {
    useNotificationStore.setState({ notifications: [] });
    useNotificationStore.getState().setStats({ unreadCount: 0, readCount: 0, archivedCount: 0 });
    renderHook(() => useReadOpenedChatNotices());
    show(true);
    await Promise.resolve();
    expect(list).not.toHaveBeenCalled();
  });

  it('asks while the counts are not read yet', async () => {
    useNotificationStore.setState({ notifications: [], unreadCount: 0, readCount: 0, archivedCount: 0, statsLoaded: false });
    renderHook(() => useReadOpenedChatNotices());
    show(true);
    await waitFor(() => expect(list).toHaveBeenCalledTimes(1));
  });

  it('asks when a notice has arrived unread since the counts were read', async () => {
    useNotificationStore.getState().setStats({ unreadCount: 0, readCount: 0, archivedCount: 0 });
    renderHook(() => useReadOpenedChatNotices());
    show(true);
    await waitFor(() => expect(list).toHaveBeenCalledTimes(1));
  });

  it('a mark the server refuses leaves the notice unread', async () => {
    markRead.mockRejectedValue(new Error('offline'));
    renderHook(() => useReadOpenedChatNotices());
    show(true);
    await waitFor(() => expect(markRead).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(useNotificationStore.getState().notifications.every((n) => n.status === 'unread')).toBe(true));
  });
});
