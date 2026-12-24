'use client';

import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import type { NotificationListItem } from './api';
import { isExternalNotificationHref } from './notification-href';
import { sharedChatText } from './chat-shared-text';

/** The type of the notice a person gets when a chat (plain or agent) is shared with them. */
export const CHAT_SHARED_TYPE = 'chatShared';

const TOAST_DURATION_MS = 8000;
const SHOWN_MAX = 200;
const shown = new Set<string>();

/** True when the chat is the one open on this page, so telling the reader about it adds nothing. */
function isOpenHere(conversationId: string): boolean {
  if (typeof window === 'undefined') return false;
  if (!window.location.pathname.replace(/\/+$/, '').endsWith('/chat')) return false;
  return new URLSearchParams(window.location.search).get('conversationId') === conversationId;
}

/**
 * A chat shared with you pops up as a toast that opens it, as its Inbox row does: plain chats and agent chats alike.
 * Only a live push does; a notice read back after a reconnect or a reload stays in the Inbox. Each notice pops up once,
 * and not while that chat is already open.
 */
export function popUpChatShared(n: NotificationListItem): void {
  if (n?.type !== CHAT_SHARED_TYPE || !n._id) return;
  if (n.status !== undefined && n.status !== 'unread') return;
  if (shown.has(n._id)) return;
  const link = n.redirectLink?.trim() ?? '';
  if (!link || isExternalNotificationHref(link)) return;
  const text = sharedChatText(n, (key, options) => i18n.t(key, options) as string);
  if (!text) return;
  if (isOpenHere(String(n.payload?.conversationId))) return;
  shown.add(n._id);
  if (shown.size > SHOWN_MAX) shown.delete(shown.values().next().value as string);
  toast.info(text.title, {
    description: text.message,
    icon: 'chat',
    duration: TOAST_DURATION_MS,
    // It comes up in the middle of whatever the reader is doing, so it leaves their buttons free.
    placement: 'clear',
    action: {
      label: i18n.t('notifications.chatShared.open'),
      href: link.startsWith('/') ? link : `/${link}`,
    },
  });
}

/** Tests only. */
export function resetChatSharedPopUpsForTests(): void {
  shown.clear();
}
