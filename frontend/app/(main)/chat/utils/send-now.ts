import i18n from 'i18next';
import { chatExtension } from '@/config';
import { toast } from '@/lib/store/toast-store';
import { useChatStore } from '@/app/(main)/chat/store';
import type { ChatSlot, QueuedSend } from '@/app/(main)/chat/types';
import { canSteerSlot, steerRunningTask } from '@/app/(main)/chat/steering';
import { canSteerClassic, isPlainQuestion, offerQueuedToRunningAnswer } from './steer-classic';
import { pairedSlotIdOf, queueOf, removeQueued, requeueFirst } from './queued-send';

/*
 * Send now: a queued question does not wait for the answer that runs. It joins the running task as a message, as a typed
 * one does, and the answer goes on. A durable run takes it as a message; a classic answer reads it before its next
 * model call. Anything else (a temporary chat, an agent chat) waits for the answer to end, with no Send now. A refused question ahead, a held queue or
 * a compare turn to settle still apply to what the queue sends later.
 */

/**
 * A durable run of this tab's own that can still take a message. A run another person holds, or a queue the extension
 * holds back, is not offered it.
 */
export const canSendNow = (slot: ChatSlot | undefined): boolean =>
  (canSteerSlot(slot) || canSteerClassic(slot)) && !chatExtension.queue.isHeld(slot as ChatSlot);

/** The question joins the running task. What the task cannot take goes back first in line, for the queue to send. */
function steerQueued(slotId: string, item: QueuedSend): void {
  removeQueued(slotId, item.clientMessageId);
  void steerRunningTask(slotId, item.query, item.attachments ?? []).then((outcome) => {
    if (outcome.status === 'queued') {
      const slot = useChatStore.getState().slots[slotId];
      if (slot) {
        useChatStore.getState().updateSlot(slotId, {
          queuedSteers: [...(slot.queuedSteers ?? []), { messageSeq: outcome.messageSeq, text: item.query }],
        });
      }
      toast.success(i18n.t('chat.steering.added'), { description: i18n.t('chat.steering.addedDescription') });
    } else if (outcome.status === 'next_run') {
      toast.success(i18n.t('chat.steering.nextRun'), { description: i18n.t('chat.steering.nextRunDescription') });
    } else if (outcome.status === 'not_active') {
      // The task ended meanwhile and the chat is free: the queue sends it as the next turn.
      requeueFirst(slotId, item);
    } else {
      requeueFirst(slotId, item, i18n.t('chat.steering.failed'));
    }
  });
}

/** Sends the question into the running task. A refused one is retried, not sent now. */
export function sendQueuedNow(slotId: string, id: string): boolean {
  const slot = useChatStore.getState().slots[slotId];
  const item = queueOf(slot).find((q) => q.clientMessageId === id);
  if (!item || item.failed || item.steering || !canSendNow(slot)) return false;
  // A classic answer reads it before its next model call: the question stays queued until the answer says it read it.
  if (!canSteerSlot(slot)) {
    if (!isPlainQuestion(item)) return false;
    void offerQueuedToRunningAnswer(slotId, id);
    return true;
  }
  steerQueued(slotId, item);
  return true;
}

/** The shortcut: the first question of the slot's queue, else of its paired slot's. */
export function sendFirstQueuedNow(slotId: string): boolean {
  for (const id of [slotId, pairedSlotIdOf(slotId)]) {
    const first = id ? queueOf(useChatStore.getState().slots[id])[0] : undefined;
    if (id && first && sendQueuedNow(id, first.clientMessageId)) return true;
  }
  return false;
}
