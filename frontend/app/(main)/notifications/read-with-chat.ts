'use client';

import { useEffect } from 'react';
import { usePathname } from 'next/navigation';
import { notificationExtension } from '@/config';
import { useChatStore } from '@/chat/store';
import { NotificationsApi, type NotificationListItem, type NotificationRequestOptions } from './api';
import { takeUnreadAtStart } from './catch-up';
import { CHAT_SHARED_TYPE } from './chat-shared';
import { useNotificationStore } from './store';

/** shortcut: the API's largest page. A chat's notice behind 100 newer unread ones stays unread; ask by chat if people get there. */
const UNREAD_PAGE = 100;
/** Read behind the chat the person opened: a failure is not theirs to hear about. */
const QUIET = { suppressErrorToast: true };

/** Notices the reader has now seen: read here and in the bell's count at once, then on the server, whose count stands. */
export function markNoticesRead(ids: readonly string[], ...request: [NotificationRequestOptions?]): void {
  if (ids.length === 0) return;
  const seen = new Set(ids);
  useNotificationStore.setState((s) => {
    const listed = s.notifications.filter((n) => seen.has(n._id));
    const alreadyRead = listed.filter((n) => n.status !== 'unread').length;
    return {
      notifications: s.notifications.map((n) => (seen.has(n._id) && n.status === 'unread' ? { ...n, status: 'read' } : n)),
      unreadCount: Math.max(0, s.unreadCount - (seen.size - alreadyRead)),
    };
  });
  void Promise.all(
    // One that fails stays unread in the Inbox: an extra unread is the safe failure.
    ids.map((id) => NotificationsApi.markRead(id, ...request).catch(() => useNotificationStore.getState().markUnread(id))),
  )
    .then(async () => useNotificationStore.getState().setStats(await NotificationsApi.getStats(...request)))
    .catch(() => {
      // The count stands until the next read.
    });
}

/** The chat whose opening reads this notice: one that only says something happened there, never one that waits on the reader. */
const readByOpening = (n: NotificationListItem): unknown =>
  n.type === CHAT_SHARED_TYPE ? n.payload?.conversationId : notificationExtension.chatReadBy(n);

/**
 * The newest UNREAD_PAGE unread notices. The chat the app opens on goes by the page the first connect reads: only what
 * that page left out is asked for, and what came live since, or was read here, is in the store.
 */
async function newestUnread(): Promise<NotificationListItem[]> {
  const ask = async (params: { limit: number; cursor?: string }) =>
    (await NotificationsApi.list({ status: 'unread', ...params }, QUIET)).notifications;
  const atStart = await takeUnreadAtStart();
  if (!atStart) return ask({ limit: UNREAD_PAGE });
  const { notifications: first, hasMore, cursor } = atStart;
  const rest = hasMore && cursor ? await ask({ limit: UNREAD_PAGE - first.length, cursor }) : [];
  const known = [...first, ...rest, ...useNotificationStore.getState().notifications];
  return [...new Map(known.map((n) => [n._id, n])).values()].filter((n) => n.status === 'unread');
}

async function readNoticesOf(chatId: string): Promise<void> {
  const { statsLoaded, unreadCount, notifications: listed } = useNotificationStore.getState();
  // Nothing is unread. A notice that arrived since the counts were read is in the list before they are read again.
  if (statsLoaded && unreadCount === 0 && !listed.some((n) => n.status === 'unread')) return;
  const ids = (await newestUnread()).filter((n) => readByOpening(n) === chatId).map((n) => n._id);
  markNoticesRead(ids, QUIET);
}

/**
 * Opening a chat, from anywhere, reads its notices in the Inbox, as it clears the chat's unread dot: once its messages
 * have loaded, so a chat that could not be opened keeps them. Once per opening: one marked unread again stays so.
 */
export function useReadOpenedChatNotices(): void {
  const onChatPage = usePathname()?.replace(/\/+$/, '') === '/chat';
  const loaded = useChatStore((s) => {
    const slot = s.activeSlotId ? s.slots[s.activeSlotId] : undefined;
    return slot?.hasLoaded ? slot.convId : null;
  });
  const opened = onChatPage ? loaded : null;
  useEffect(() => {
    if (opened) readNoticesOf(opened).catch(() => undefined);
  }, [opened]);
}
