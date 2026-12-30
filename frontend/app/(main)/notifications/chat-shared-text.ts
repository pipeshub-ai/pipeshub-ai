import type { NotificationListItem } from './api';

/**
 * A "chat shared with you" notification is stored with plain English text, so it is built here
 * from its payload in the viewer's language. A row without a sharer name keeps the stored text.
 */
export function sharedChatText(
  n: NotificationListItem,
  t: (key: string, options?: Record<string, unknown>) => string,
): { title: string; message: string } | null {
  const payload = n.payload ?? {};
  const name = typeof payload.sharerName === 'string' && payload.sharerName.trim()
    ? payload.sharerName.trim()
    : t('notifications.chatShared.someone');
  if (typeof payload.conversationId !== 'string') return null;
  const chat = typeof payload.chatTitle === 'string' ? payload.chatTitle.trim() : '';
  return {
    title: t(payload.agentKey ? 'notifications.chatShared.titleAgent' : 'notifications.chatShared.title', { name }),
    message: chat
      ? t('notifications.chatShared.body', { chat })
      : t('notifications.chatShared.bodyNoTitle', { place: t('nav.shared') }),
  };
}
