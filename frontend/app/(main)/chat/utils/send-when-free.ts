import i18n from 'i18next';
import { chatExtension } from '@/config';
import { settleBeforeSend } from '@/app/(main)/chat/compare/compare-controller';
import { useCompareStore } from '@/app/(main)/chat/compare/compare-store';
import { useChatStore } from '@/app/(main)/chat/store';
import type { ChatSlot } from '@/app/(main)/chat/types';
import { ATTACHMENT_ONLY_STREAM_QUERY, buildStreamChatRequestForSlot } from '@/app/(main)/chat/runtime';
import { streamMessageForSlot } from '@/app/(main)/chat/streaming';
import { isPlainChat, nothingOpenText, picksAreClosed } from './open-scope';
import { markSentFromQueue, queueOf, requeueFirst, takeFirst } from './queued-send';

/**
 * The page is going away (a reload, the tab closing). The answer it cuts short frees the chat, but a question sent then
 * is cut too, after it left the queue: it stays queued instead, and the tab's copy brings it back. A leave that did not
 * happen (a cancelled prompt) is forgotten after a moment, since the page is still here to run the timer.
 */
let leaving = false;
const LEAVE_FORGOTTEN_MS = 2000;
if (typeof window !== 'undefined') {
  const leave = () => {
    leaving = true;
    window.setTimeout(() => {
      leaving = false;
    }, LEAVE_FORGOTTEN_MS);
  };
  window.addEventListener('beforeunload', leave);
  window.addEventListener('pagehide', leave);
}

/**
 * Whether the slot's first queued question may go now: nothing runs or stops in the chat, nothing refused waits ahead
 * of it, and the extension holds nothing back.
 */
export function queueMayGo(slot: ChatSlot | undefined): boolean {
  const first = queueOf(slot)[0];
  return Boolean(
    slot &&
      first &&
      !first.failed &&
      !slot.isStreaming &&
      !slot.stopping &&
      !slot.remoteRunInProgress &&
      !chatExtension.queue.isHeld(slot),
  );
}

/**
 * Sends the first queued question now. It leaves the queue as it goes, so it goes out once; a refusal puts it back.
 * Returns whether a send started.
 */
export function sendNextQueued(slotId: string): boolean {
  if (leaving || !queueMayGo(useChatStore.getState().slots[slotId])) return false;
  // As with a typed send, an unchosen compare turn is settled first; the question stays queued until it is.
  const settling = settleBeforeSend(slotId);
  if (settling) {
    void settling.then((settled) => {
      if (settled) return sendNextQueued(slotId);
      // Refused: it waits with the reason until the person has chosen an answer and tries again.
      const first = queueOf(useChatStore.getState().slots[slotId])[0];
      if (first) requeueFirst(slotId, first, useCompareStore.getState().turns[slotId]?.chooseReason ?? i18n.t('chat.compare.chooseFailed'));
    });
    return false;
  }
  const queued = takeFirst(slotId);
  if (!queued) return false;
  const apiQuery = queued.query || (queued.attachments?.length ? ATTACHMENT_ONLY_STREAM_QUERY : '');
  // Nothing to ask (an empty message never queues): it is dropped.
  if (!apiQuery) return false;
  const request = buildStreamChatRequestForSlot(slotId, apiQuery, undefined, undefined, queued.mentionIds?.length ? { mentionIds: queued.mentionIds } : undefined);
  if (!request) {
    // Every picked source is closed to the person now: it waits with the reason until they choose others and retry.
    const state = useChatStore.getState();
    const closed = isPlainChat(state, slotId) && picksAreClosed(state, slotId);
    requeueFirst(slotId, queued, closed ? nothingOpenText('picked') : undefined);
    return false;
  }
  if (queued.attachments?.length) request.attachments = queued.attachments;
  if (queued.requestExtras) request.requestExtras = queued.requestExtras;
  Object.assign(request, queued.turn);
  Object.assign(request, chatExtension.queue.requestFields(queued));
  markSentFromQueue(queued, request);
  void streamMessageForSlot(slotId, queued.query, request);
  // The stream marks the slot before its first await; one that did not start leaves the question first in line.
  if (!useChatStore.getState().slots[slotId]?.isStreaming) {
    requeueFirst(slotId, queued);
    return false;
  }
  return true;
}
