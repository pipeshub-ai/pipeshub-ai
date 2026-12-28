import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, renderHook, waitFor } from '@testing-library/react';

let pathname = '/chat/';
vi.mock('next/navigation', () => ({ usePathname: () => pathname }));

import { notificationExtension } from '@/config';
import { useChatStore } from '@/chat/store';
import { NotificationsApi, type NotificationListItem } from '../api';
import { useNotificationStore } from '../store';
import { useReadOpenedChatNotices } from '../read-with-chat';
import { AT_START_FRESH_MS, keepUnreadAtStart, resetCatchUp } from '../catch-up';
import { clearSessionCache } from '@/lib/api/session-cache';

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
  resetCatchUp();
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

  describe('the chat the app opens on goes by the unread page the first connect reads', () => {
    const page = (notifications: NotificationListItem[], more: { hasMore: boolean; cursor: string } | null = null) =>
      ({ notifications, hasMore: false, cursor: null, ...more });
    const marked = () => markRead.mock.calls.map(([id]) => id);
    /** No list of them on screen, as on any page just opened. */
    const justOpened = () => useNotificationStore.setState({ notifications: [], unreadCount: 0, statsLoaded: false });

    it('and asks for nothing more, also while that page is on its way', async () => {
      justOpened();
      let answer: (rows: NotificationListItem[]) => void = () => {};
      keepUnreadAtStart(new Promise((resolve) => (answer = (rows) => resolve(page(rows)))));
      renderHook(() => useReadOpenedChatNotices());
      show(true);
      await act(async () => answer(UNREAD));
      await waitFor(() => expect(marked()).toEqual(['shared', 'extra']));
      expect(list).not.toHaveBeenCalled();
    });

    it('with what came live since, and without what was read here since', async () => {
      keepUnreadAtStart(Promise.resolve(page(UNREAD)));
      const live = row('live', 'chatShared', { conversationId: 'c1' });
      useNotificationStore.setState({ notifications: [live, { ...UNREAD[0], status: 'read' }] });
      renderHook(() => useReadOpenedChatNotices());
      show(true);
      await waitFor(() => expect(marked().sort()).toEqual(['extra', 'live']));
      expect(list).not.toHaveBeenCalled();
    });

    it('asks only for the rest of the hundred when that page did not hold them all', async () => {
      justOpened();
      keepUnreadAtStart(Promise.resolve(page(UNREAD.slice(0, 2), { hasMore: true, cursor: 'after-2' })));
      list.mockResolvedValue(page(UNREAD.slice(2)));
      renderHook(() => useReadOpenedChatNotices());
      show(true);
      await waitFor(() => expect(marked()).toEqual(['shared', 'extra']));
      expect(list.mock.calls).toEqual([[{ status: 'unread', limit: 98, cursor: 'after-2' }, { suppressErrorToast: true }]]);
    });

    it.each([
      ['that read failed', () => keepUnreadAtStart(Promise.reject(new Error('busy')))],
      ['it is older than a minute', () => {
        const now = vi.spyOn(Date, 'now').mockReturnValue(1_000_000);
        keepUnreadAtStart(Promise.resolve(page([])));
        return () => now.mockReturnValue(1_000_000 + AT_START_FRESH_MS);
      }],
      ['it was read for another session', () => {
        keepUnreadAtStart(Promise.resolve(page([])));
        return () => clearSessionCache();
      }],
    ])('asks for them itself when %s', async (_why, keep) => {
      const later = keep();
      await act(async () => {});
      later?.();
      useNotificationStore.setState({ notifications: UNREAD, unreadCount: 4, statsLoaded: false });
      renderHook(() => useReadOpenedChatNotices());
      show(true);
      await waitFor(() => expect(marked()).toEqual(['shared', 'extra']));
      expect(list).toHaveBeenCalledWith({ status: 'unread', limit: 100 }, { suppressErrorToast: true });
      vi.mocked(Date.now).mockRestore?.();
    });

    it('is gone by once: the next chat opened asks', async () => {
      justOpened();
      keepUnreadAtStart(Promise.resolve(page(UNREAD)));
      renderHook(() => useReadOpenedChatNotices());
      show(true);
      await waitFor(() => expect(marked()).toEqual(['shared', 'extra']));
      act(() => useChatStore.setState({ activeSlotId: 's2', slots: { s2: { convId: 'c2', hasLoaded: true } } } as never));
      await waitFor(() => expect(list).toHaveBeenCalledTimes(1));
    });
  });

  it('a mark the server refuses leaves the notice unread', async () => {
    markRead.mockRejectedValue(new Error('offline'));
    renderHook(() => useReadOpenedChatNotices());
    show(true);
    await waitFor(() => expect(markRead).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(useNotificationStore.getState().notifications.every((n) => n.status === 'unread')).toBe(true));
  });
});
