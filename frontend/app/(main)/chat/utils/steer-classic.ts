import i18n from 'i18next';
import { chatExtension } from '@/config';
import { toast } from '@/lib/store/toast-store';
import { ChatApi } from '@/app/(main)/chat/api';
import { useChatStore } from '@/app/(main)/chat/store';
import type { ChatSlot, QueuedSend } from '@/app/(main)/chat/types';
import { markSteering, queueOf, removeQueued } from './queued-send';

/** The stream's custom event naming the questions the answer's loop has read. */
export const STEER_READ_EVENT = 'steer_read';

/**
 * Questions already handed to a running classic answer (`runId:id`), or refused by it, so each is offered once per answer. Not in the queue
 * item: the queue is copied to the tab's storage and a reload must start from a clean slate.
 */
const offered = new Set<string>();

/**
 * A classic answer of this tab's own that can read a message midway: a real conversation with a run id, not a regeneration (its answer replaces an old one, above where the question would be stored), not an agent
 * chat (its route has no steer yet), not a durable run (those are steered by `steerRunningTask`).
 */
export function canSteerClassic(slot: ChatSlot | undefined): slot is ChatSlot {
  return Boolean(
    slot &&
      slot.isStreaming &&
      !slot.stopping &&
      !slot.durableRun &&
      !slot.routePending &&
      !slot.regenerateMessageId &&
      !slot.isTemporaryChat &&
      !slot.threadAgentId &&
      slot.convId &&
      slot.runId &&
      !chatExtension.queue.isHeld(slot),
  );
}

/**
 * Only a plain question goes midway: files, a /command, sources named with `@` or a queued turn's own request fields
 * need the request a new turn builds, so they wait for the answer as before.
 */
export const isPlainQuestion = (item: QueuedSend): boolean =>
  !item.failed &&
  !item.attachments?.length &&
  !item.mentionIds?.length &&
  !item.requestExtras &&
  !item.turn &&
  item.query.trim().length > 0 &&
  !item.query.trimStart().startsWith('/');

/**
 * Offers the slot's queued questions, in order, to the answer that streams. The first one it does not take, or that
 * must wait, ends the offer: a later one never overtakes it. Every question stays queued; the answer's `steer_read`
 * takes it out, and one not read by the time the answer ends is sent as a new turn by the queue, as it always was.
 */
export async function offerQueuedToRunningAnswer(slotId: string, onlyId?: string): Promise<void> {
  for (const item of queueOf(useChatStore.getState().slots[slotId])) {
    if (onlyId && item.clientMessageId !== onlyId) continue;
    const slot = useChatStore.getState().slots[slotId];
    if (!canSteerClassic(slot)) return;
    // Per run: what the last answer did not read is offered to the next one.
    const key = `${slot.runId}:${item.clientMessageId}`;
    if (offered.has(key)) continue;
    if (!isPlainQuestion(item)) return;
    offered.add(key);
    // The row shows it at once: the answer reads it at its next step, a few seconds on.
    markSteering(slotId, item.clientMessageId, true);
    try {
      const { status } = await ChatApi.steerStream(slot.convId as string, slot.runId as string, item.clientMessageId, item.query);
      if (status !== 'accepted') {
        markSteering(slotId, item.clientMessageId, false);
        return;
      }
    } catch {
      markSteering(slotId, item.clientMessageId, false);
      return;
    }
  }
}

/** The answer read these questions: they are part of the turn now, so they leave the queue. */
export function steerRead(slotId: string, ids: readonly string[]): void {
  const queue = queueOf(useChatStore.getState().slots[slotId]);
  let read = 0;
  for (const id of ids) {
    if (!queue.some((q) => q.clientMessageId === id)) continue;
    removeQueued(slotId, id);
    read += 1;
  }
  if (read > 0) {
    toast.success(i18n.t('chat.steering.added'), { description: i18n.t('chat.steering.addedDescription') });
  }
}


/** The ids a `steer_read` event names. */
export function steerReadIds(value: unknown): string[] {
  const ids = (value as { ids?: unknown } | null)?.ids;
  return Array.isArray(ids) ? ids.filter((id): id is string => typeof id === 'string') : [];
}
