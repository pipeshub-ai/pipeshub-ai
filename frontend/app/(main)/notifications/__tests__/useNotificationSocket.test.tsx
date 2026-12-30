import { describe, it, expect, vi, beforeEach } from 'vitest';
import { logoutAndRedirect } from '@/config';
import { renderHook } from '@testing-library/react';
import { useNotificationSocket } from '../websocket-manager';
import { resetCatchUp, takeUnreadAtStart } from '../catch-up';
import { useNotificationStore } from '../store';
import type { NotificationListItem } from '../api';
import { useToastStore } from '@/lib/store/toast-store';
import { resetChatSharedPopUpsForTests } from '../chat-shared';

const authState = {
  accessToken: 'jwt-test',
  isAuthenticated: true,
  isHydrated: true,
};

const onMissedMock = vi.fn();
const onStartMock = vi.fn();
const onForceLogoutMock = vi.fn();

vi.mock('@/config', async () => ({
  useAuthStore: (fn: (s: typeof authState) => unknown) => fn(authState),
  logoutAndRedirect: vi.fn(),
  notificationExtension: {
    ...(await vi.importActual<typeof import('../notification-extension')>('../notification-extension'))
      .defaultNotificationExtension,
    onMissedNotifications: (...args: unknown[]) => onMissedMock(...args),
    onUnreadAtStart: (...args: unknown[]) => onStartMock(...args),
    onForceLogout: (...args: unknown[]) => onForceLogoutMock(...args),
  },
}));

const socketHandlers = new Map<string, (...a: unknown[]) => unknown>();
const connectMock = vi.fn((_token?: string) => ({
  connected: false,
  on: vi.fn((event: string, fn: (...a: unknown[]) => unknown) => socketHandlers.set(event, fn)),
  off: vi.fn(),
}));

const disconnectMock = vi.fn();
const ensureMock = vi.fn();

vi.mock('@/lib/socket/notification-socket', () => ({
  connectNotificationSocket: (...args: unknown[]) => connectMock(...args),
  disconnectNotificationSocket: () => disconnectMock(),
  ensureNotificationSocketConnected: () => ensureMock(),
}));

const getStatsMock = vi.fn(() =>
  Promise.resolve({
    unreadCount: 0,
    readCount: 0,
    archivedCount: 0,
  }),
);

const listMock = vi.fn((..._args: unknown[]) =>
  Promise.resolve({
    notifications: [] as NotificationListItem[],
    cursor: null,
    hasMore: false,
  }),
);

vi.mock('../api', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../api')>();
  return {
    ...actual,
    NotificationsApi: {
      list: (...args: unknown[]) => listMock(...args),
      getStats: () => getStatsMock(),
    },
  };
});

describe('useNotificationSocket', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    socketHandlers.clear();
    resetCatchUp();
    useNotificationStore.setState({ notifications: [], isPanelOpen: false });
    authState.accessToken = 'jwt-test';
    authState.isAuthenticated = true;
    authState.isHydrated = true;
  });

  it('connects when authenticated and hydrated', () => {
    renderHook(() => {
      useNotificationSocket();
    });
    expect(connectMock).toHaveBeenCalledWith('jwt-test');
  });

  it('disconnects on unmount', () => {
    const { unmount } = renderHook(() => {
      useNotificationSocket();
    });
    unmount();
    expect(disconnectMock).toHaveBeenCalled();
  });

  it('refetches stats when the tab becomes visible', async () => {
    renderHook(() => {
      useNotificationSocket();
    });

    getStatsMock.mockClear();

    Object.defineProperty(document, 'visibilityState', {
      configurable: true,
      value: 'visible',
    });
    document.dispatchEvent(new Event('visibilitychange'));

    await vi.waitFor(() => {
      expect(getStatsMock).toHaveBeenCalled();
    });
  });

  it('reconnects with a new token when accessToken changes', () => {
    const { rerender } = renderHook(() => {
      useNotificationSocket();
    });

    expect(connectMock).toHaveBeenCalledWith('jwt-test');

    authState.accessToken = 'jwt-rotated';
    rerender();

    expect(connectMock).toHaveBeenCalledWith('jwt-rotated');
    expect(disconnectMock).toHaveBeenCalled();
  });

  describe('bug-bash #5: nothing pushed while the socket was down is lost', () => {
    const row = (id: string, createdAt: string, over: Partial<NotificationListItem> = {}): NotificationListItem => ({
      _id: id,
      type: 'chat.mentioned',
      status: 'unread',
      createdAt,
      ...over,
    });
    const unreadPage = (rows: NotificationListItem[]) =>
      listMock.mockImplementationOnce(() => Promise.resolve({ notifications: rows, cursor: null, hasMore: false }));
    const connectEvent = async () => {
      await (socketHandlers.get('connect')?.() as Promise<void>);
    };

    it('the first connect only marks what is there; a reconnect hands on the unread rows newer than that, oldest first', async () => {
      renderHook(() => {
        useNotificationSocket();
      });
      unreadPage([row('a', '2026-10-22T13:00:00.000Z')]);
      await connectEvent();
      expect(onMissedMock).not.toHaveBeenCalled();
      expect(listMock).toHaveBeenCalledWith({ status: 'unread' });

      unreadPage([
        row('c', '2026-10-22T13:31:00.000Z'),
        row('b', '2026-10-22T13:30:00.000Z'),
        row('a', '2026-10-22T13:00:00.000Z'),
      ]);
      await connectEvent();
      expect(onMissedMock).toHaveBeenCalledTimes(1);
      expect((onMissedMock.mock.calls[0]![0] as NotificationListItem[]).map((n) => n._id)).toEqual(['b', 'c']);
      expect(useNotificationStore.getState().notifications.map((n) => n._id)).toEqual(['c', 'b']);
      expect(getStatsMock).toHaveBeenCalled();
    });

    it('the first connect after a load, and after signing in again, hands the unread page to onUnreadAtStart once', async () => {
      const { rerender } = renderHook(() => {
        useNotificationSocket();
      });
      const page = [row('b', '2026-10-22T13:30:00.000Z'), row('a', '2026-10-22T13:00:00.000Z')];
      unreadPage(page);
      await connectEvent();
      expect(onStartMock).toHaveBeenCalledTimes(1);
      expect(onStartMock.mock.calls[0]![0]).toEqual(page);
      unreadPage([row('c', '2026-10-22T13:31:00.000Z'), ...page]);
      await connectEvent();
      expect(onStartMock).toHaveBeenCalledTimes(1);
      expect(onMissedMock).toHaveBeenCalledTimes(1);

      authState.isAuthenticated = false;
      rerender();
      authState.isAuthenticated = true;
      rerender();
      unreadPage(page);
      await connectEvent();
      expect(onStartMock).toHaveBeenCalledTimes(2);
    });

    it('the first connect asks for no counts when its page is all there is unread: that is the count, live ones included', async () => {
      useNotificationStore.setState({ unreadCount: 0, statsLoaded: false });
      renderHook(() => {
        useNotificationSocket();
      });
      let answer: (rows: NotificationListItem[]) => void = () => {};
      listMock.mockImplementationOnce(
        () => new Promise((resolve) => (answer = (notifications) => resolve({ notifications, cursor: null, hasMore: false }))),
      );
      const connected = connectEvent();
      socketHandlers.get('newNotification')?.(row('live', '2026-10-22T14:00:00.000Z'));
      answer([row('b', '2026-10-22T13:30:00.000Z'), row('a', '2026-10-22T13:00:00.000Z')]);
      await connected;
      expect(getStatsMock).not.toHaveBeenCalled();
      expect(useNotificationStore.getState()).toMatchObject({ unreadCount: 3, statsLoaded: true });
    });

    it('keeps that page for the chat the app opens on only while the line holds: what comes after a drop is not in it', async () => {
      renderHook(() => {
        useNotificationSocket();
      });
      unreadPage([row('a', '2026-10-22T13:00:00.000Z')]);
      await connectEvent();
      socketHandlers.get('disconnect')?.('transport close');
      expect(await takeUnreadAtStart()).toBeNull();
    });

    it.each([
      ['read here', () => {}, 0],
      ['counted', () => useNotificationStore.getState().setStats({ unreadCount: 0, readCount: 9, archivedCount: 0 }), 1],
    ])('what was %s while that page was on its way stands: the page is older', async (_what, meanwhile, statsRead) => {
      const known = row('b', '2026-10-22T13:30:00.000Z');
      useNotificationStore.setState({ notifications: [{ ...known, status: 'read' }], unreadCount: 0, statsLoaded: false });
      renderHook(() => {
        useNotificationSocket();
      });
      let answer: () => void = () => {};
      const others = statsRead ? [row('a', '2026-10-22T13:00:00.000Z')] : [];
      listMock.mockImplementationOnce(
        () => new Promise((resolve) => (answer = () => resolve({ notifications: [known, ...others], cursor: null, hasMore: false }))),
      );
      const connected = connectEvent();
      meanwhile();
      answer();
      await connected;
      expect(useNotificationStore.getState().unreadCount).toBe(0);
      expect(getStatsMock).toHaveBeenCalledTimes(statsRead);
    });

    it('asks for them when more is unread than the page holds', async () => {
      renderHook(() => {
        useNotificationSocket();
      });
      getStatsMock.mockResolvedValueOnce({ unreadCount: 57, readCount: 0, archivedCount: 0 });
      listMock.mockResolvedValueOnce({ notifications: [row('a', '2026-10-22T13:00:00.000Z')], cursor: 'next' as never, hasMore: true });
      await connectEvent();
      expect(useNotificationStore.getState().unreadCount).toBe(57);
    });

    it('a row that already came live is not handed on again', async () => {
      renderHook(() => {
        useNotificationSocket();
      });
      unreadPage([]);
      await connectEvent();
      socketHandlers.get('newNotification')?.(row('live', '2026-10-22T14:00:00.000Z'));
      unreadPage([row('live', '2026-10-22T14:00:00.000Z')]);
      await connectEvent();
      expect(onMissedMock).not.toHaveBeenCalled();
    });

    it('the network coming back, or the tab coming into view, brings back a socket that gave up', () => {
      renderHook(() => {
        useNotificationSocket();
      });
      window.dispatchEvent(new Event('online'));
      expect(ensureMock).toHaveBeenCalledTimes(1);
      Object.defineProperty(document, 'visibilityState', { configurable: true, value: 'visible' });
      document.dispatchEvent(new Event('visibilitychange'));
      expect(ensureMock).toHaveBeenCalledTimes(2);
    });
  });

  describe('the server ends the session', () => {
    it('hands on why, signs out and stops the socket on force_logout session_ended', () => {
      renderHook(() => {
        useNotificationSocket();
      });
      const sock = connectMock.mock.results[0].value as { on: ReturnType<typeof vi.fn> };
      const onForceLogout = sock.on.mock.calls.find(([event]) => event === 'force_logout')?.[1] as (p: unknown) => void;

      disconnectMock.mockClear();
      onForceLogout({ reason: 'session_ended', message: 'This account is disabled' });

      expect(logoutAndRedirect).toHaveBeenCalledTimes(1);
      expect(onForceLogoutMock).toHaveBeenCalledWith('This account is disabled');
      expect(onForceLogoutMock.mock.invocationCallOrder[0]).toBeLessThan(
        vi.mocked(logoutAndRedirect).mock.invocationCallOrder[0]!,
      );
      expect(disconnectMock).toHaveBeenCalled();
    });

    it('signs out also when handing on the reason fails', () => {
      renderHook(() => {
        useNotificationSocket();
      });
      const sock = connectMock.mock.results[0].value as { on: ReturnType<typeof vi.fn> };
      const onForceLogout = sock.on.mock.calls.find(([event]) => event === 'force_logout')?.[1] as (p: unknown) => void;
      onForceLogoutMock.mockImplementationOnce(() => {
        throw new Error('storage is blocked');
      });

      expect(() => onForceLogout({ reason: 'session_ended' })).toThrow('storage is blocked');

      expect(logoutAndRedirect).toHaveBeenCalledTimes(1);
    });
  });

  describe('listeners', () => {
    it('removes exactly what it added on unmount and on a token change', () => {
      const { rerender, unmount } = renderHook(() => {
        useNotificationSocket();
      });
      const first = connectMock.mock.results[0].value as { on: ReturnType<typeof vi.fn>; off: ReturnType<typeof vi.fn> };
      const added = first.on.mock.calls.map(([event, handler]) => [event, handler]);
      expect(added.length).toBeGreaterThan(0);

      authState.accessToken = 'jwt-rotated';
      rerender();
      expect(first.off.mock.calls.map(([event, handler]) => [event, handler])).toEqual(added);

      const second = connectMock.mock.results[1].value as { on: ReturnType<typeof vi.fn>; off: ReturnType<typeof vi.fn> };
      unmount();
      expect(second.off.mock.calls.length).toBe(second.on.mock.calls.length);
    });
  });

  describe('a chat shared with you', () => {
    it('pops up when its push arrives, and goes in the Inbox list', () => {
      resetChatSharedPopUpsForTests();
      useToastStore.getState().clearAll();
      useNotificationStore.setState({ isPanelOpen: true });
      renderHook(() => {
        useNotificationSocket();
      });
      const n = {
        _id: 'share-1',
        type: 'chatShared',
        status: 'unread',
        title: 'Ann shared a chat with you',
        message: '',
        redirectLink: '/chat/?conversationId=c9',
        payload: { conversationId: 'c9', sharerName: 'Ann', chatTitle: 'Q3 plan' },
        createdAt: '2026-12-14T10:00:00.000Z',
      } as NotificationListItem;
      socketHandlers.get('newNotification')?.(n);
      const shown = useToastStore.getState().toasts.filter((t) => !t.isExiting);
      expect(shown.map((t) => t.title)).toEqual(['Ann shared a chat with you']);
      expect(shown[0].action?.href).toBe('/chat/?conversationId=c9');
      expect(useNotificationStore.getState().notifications.map((x) => x._id)).toContain('share-1');
    });
  });
});
