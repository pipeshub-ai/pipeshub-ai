'use client';

import { i18n } from '@/lib/i18n';
import { toast } from '@/lib/store/toast-store';
import { buildChatHref } from '../build-chat-url';
import { useChatStore } from '../store';
import { turnOfBranchSlot } from '../compare/compare-store';
import { readTemporaryChatSession } from './temporary-chat-session';
import { chatExtension } from '@/config';

const TOAST_DURATION_MS = 8000;

/** True when the user can see this slot's thread right now: the active one, or one an edition shows beside it. */
function isSlotInView(slotId: string, activeSlotId: string | null): boolean {
  const slot = useChatStore.getState().slots[slotId];
  const onScreen = activeSlotId === slotId || (slot !== undefined && chatExtension.slot.isOnScreen(slot, activeSlotId));
  if (!onScreen) return false;
  // The active slot stays set after leaving the chat area, so the route decides.
  return typeof window === 'undefined' || window.location.pathname.startsWith('/chat');
}

function titleOf(conversationId: string): string | undefined {
  const { conversations, sharedConversations, agentConversations } = useChatStore.getState();
  const found = [...conversations, ...agentConversations, ...sharedConversations]
    .find((c) => c.id === conversationId);
  return found?.title?.trim() || undefined;
}

/**
 * Tell the user an answer finished in a chat they are not looking at: a toast
 * that opens it at that answer (`answerId`, when known), and an unread dot on
 * its sidebar row until they do.
 *
 * Stopped runs and failures are not announced. `wasStopped` is read by the
 * caller before the run settles, because settling clears the flag.
 */
export function notifyAnswerFinishedInBackground(slotId: string, wasStopped: boolean, answerId?: string | null): void {
  if (wasStopped) return;

  const { slots, activeSlotId, markConversationUnread } = useChatStore.getState();
  const slot = slots[slotId];
  // A hidden compare branch is not a chat of its own: nothing to open or mark unread.
  if (!slot?.convId || turnOfBranchSlot(slotId)) return;
  // Deleting a temporary chat drops its session entry; one only left (for Collections, say) keeps it and still opens.
  if (slot.isTemporaryChat && readTemporaryChatSession()?.conversationId !== slot.convId) return;

  const inView = isSlotInView(slotId, activeSlotId);
  // A thread an extension shows inside another chat has no page of its own: that chat is its news, and opens at the answer.
  const hostId = chatExtension.slot.hostOf(slot);
  const chat = hostId ? slots[hostId] : slot;
  if (!chat?.convId) return;
  const title = titleOf(chat.convId);
  const href = buildChatHref({
    agentId: chat.threadAgentId,
    projectId: chat.projectId,
    conversationId: chat.convId,
    messageId: answerId,
  });
  // An extension may also tell a person who left the tab, not only the chat (a desktop notice).
  // Its failure must not cost the person the unread mark or the toast below.
  try {
    const told: unknown = chatExtension.stream.onAnswerReady?.({ conversationId: chat.convId, answerId, href, inView, ...(title ? { title } : {}) });
    // An async hook fails by rejecting, not throwing: it gets the same warning, never an unhandled rejection.
    if (told instanceof Promise) told.catch((error: unknown) => console.warn('onAnswerReady failed', error));
  } catch (error) {
    console.warn('onAnswerReady failed', error);
  }
  if (inView) return;

  markConversationUnread(chat.convId);

  toast.info(i18n.t('chat.answerReady.title'), {
    ...(title ? { description: title } : {}),
    duration: TOAST_DURATION_MS,
    action: {
      label: i18n.t('chat.answerReady.open'),
      href,
    },
  });
}
