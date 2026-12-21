'use client';

import { useEffect } from 'react';
import { usePathname } from 'next/navigation';
import { notificationExtension } from '@/config';
import { useChatStore } from '@/chat/store';
import { NotificationsApi, type NotificationListItem } from './api';
import { CHAT_SHARED_TYPE } from './chat-shared';
import { useNotificationStore } from './store';

/** shortcut: the API's largest page. A chat's notice behind 100 newer unread ones stays unread; ask by chat if people get there. */
const UNREAD_PAGE = 100;

/** Notices the reader has now seen: read here and in the bell's count at once, then on the server, whose count stands. */
export function markNoticesRead(ids: readonly string[]): void {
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
    ids.map((id) => NotificationsApi.markRead(id).catch(() => useNotificationStore.getState().markUnread(id))),
  )
    .then(async () => useNotificationStore.getState().setStats(await NotificationsApi.getStats()))
    .catch(() => {
      // The count stands until the next read.
    });
}

/** The chat whose opening reads this notice: one that only says something happened there, never one that waits on the reader. */
const readByOpening = (n: NotificationListItem): unknown =>
  n.type === CHAT_SHARED_TYPE ? n.payload?.conversationId : notificationExtension.chatReadBy(n);

async function readNoticesOf(chatId: string): Promise<void> {
  const { unreadCount, readCount, archivedCount } = useNotificationStore.getState();
  // Nothing is unread. All three at 0 may only mean the counts are not read yet.
  if (unreadCount === 0 && readCount + archivedCount > 0) return;
  const { notifications } = await NotificationsApi.list({ status: 'unread', limit: UNREAD_PAGE });
  markNoticesRead(notifications.filter((n) => readByOpening(n) === chatId).map((n) => n._id));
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
