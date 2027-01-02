import i18n from 'i18next';
import { chatExtension } from '@/config';
import { captureSession } from '@/lib/api/session-cache';
import type { HeldQuestion } from '@/lib/store/setup-required-store';
import { useChatStore } from '@/app/(main)/chat/store';
import type { ChatSlot, QueuedSend, StreamChatRequest } from '@/app/(main)/chat/types';
import { toast } from '@/lib/store/toast-store';
import { keepUnsent, onLines } from './composer-draft';
import { getCurrentUserId } from './current-user-id';
import { draftKeyOfSlot } from './draft-key-of-slot';

/*
 * The questions queue: a question asked while the chat is busy waits its turn instead of being refused, several of
 * them, first in first out, in this browser tab only (a reload included). The box keeps none of them: the list above
 * it shows them. `chatExtension.queue` says when a chat is busy beyond this tab's own answer, what a queued question
 * carries, and which other slot's queue shares its list and cap.
 */

/** At most this many questions wait per chat, the paired slot's included. */
export const MAX_QUEUED_SENDS = 5;

/** What a send hands the queue; the queue adds its id and time. */
export type QueuedMessage = Omit<QueuedSend, 'clientMessageId' | 'queuedAt' | 'failed'>;

const NO_QUEUE: QueuedSend[] = [];

export function queueOf(slot: Pick<ChatSlot, 'queue'> | undefined): QueuedSend[] {
  return slot?.queue ?? NO_QUEUE;
}

/**
 * A send waits instead of going out now, as `chatExtension.queue.shouldQueue` decides: by default while this tab's
 * answer streams, or behind questions already waiting.
 */
export function shouldQueueSend(slot: ChatSlot | undefined): boolean {
  return slot !== undefined && chatExtension.queue.shouldQueue(slot, queueOf(slot).length > 0);
}

const slotOf = (slotId: string): ChatSlot | undefined => useChatStore.getState().slots[slotId];

/** The slot whose queue is listed and capped with this one's, while it is open. */
export function pairedSlotIdOf(slotId: string): string | null {
  return chatExtension.queue.pairedSlotId(useChatStore.getState().slots, slotId);
}

function queuedWithPair(slotId: string): number {
  const { slots } = useChatStore.getState();
  const pair = chatExtension.queue.pairedSlotId(slots, slotId);
  return queueOf(slots[slotId]).length + (pair ? queueOf(slots[pair]).length : 0);
}

/** The tab's copy goes with it: read before the page has caught up, an older one would bring back what just went out. */
function setQueue(slotId: string, queue: QueuedSend[]): void {
  useChatStore.getState().updateSlot(slotId, { queue });
  const convId = slotOf(slotId)?.convId;
  if (convId) keepHeldSends(convId, queue);
}

/** Where a text given back goes: the open chat's box, which a paired slot shares, or the slot's own. */
function boxSlotOf(slotId: string): string {
  const { activeSlotId, slots } = useChatStore.getState();
  return activeSlotId && chatExtension.queue.pairedSlotId(slots, slotId) === activeSlotId ? activeSlotId : slotId;
}

/**
 * Leaves a question that did not go for a slot's box, its text and its files, after any that still waits for it: while
 * an edit is open the box takes none. `toEdit`: the person took it back to change it.
 */
export function leaveForBox(
  slotId: string,
  { query, attachments = [] }: Pick<QueuedSend, 'query' | 'attachments'>,
  toEdit = false,
): void {
  const { slots, updateSlot } = useChatStore.getState();
  const slot = slots[slotId];
  const texts = [...new Set([...textsForBox(slot), query])];
  const files = [...(slot?.composerRestoreFiles ?? []), ...attachments];
  updateSlot(slotId, {
    composerRestore: onLines(...texts),
    composerRestoreTexts: texts,
    composerRestoreFiles: files.length > 0 ? files : null,
    composerRestoreToEdit: toEdit,
  });
}

/** The texts that wait for a slot's box, oldest first. One left there as a whole (`composerRestore` alone) is one text. */
export function textsForBox(slot: ChatSlot | undefined): string[] {
  const joined = slot?.composerRestore;
  if (!joined) return [];
  const texts = slot.composerRestoreTexts ?? [];
  return onLines(...texts) === joined ? texts : [joined];
}

/** The slots whose box is on the page: a chat stays the active one when its page is left. */
const boxesShown = new Set<string>();

/** Says that a slot's box is on the page, until the returned call. */
export function showsBox(slotId: string): () => void {
  boxesShown.add(slotId);
  return () => void boxesShown.delete(slotId);
}

/**
 * A text goes back to the box of the chat it was written in. While its box is not on the page nobody saves that chat's
 * draft, so the text is kept with the stored one too and a reload does not lose it; the box takes it once.
 */
export function giveBackText(slotId: string, text: string): void {
  const { activeSlotId, slots } = useChatStore.getState();
  leaveForBox(slotId, { query: text });
  const slot = slots[slotId];
  if ((slotId === activeSlotId && boxesShown.has(slotId)) || !slot?.convId) return;
  const key = draftKeyOfSlot(slot);
  // Given back while the box was there for an edit, an earlier text is not in the draft yet: it joins it first.
  if (key) for (const kept of [...textsForBox(slot), text]) keepUnsent(key, kept);
}

function newQueuedId(): string {
  const cryptoApi = typeof globalThis !== 'undefined' ? globalThis.crypto : undefined;
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') return cryptoApi.randomUUID();
  return `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 12)}`;
}

/** The questions the queue sent, by id: a refusal of one goes back to the queue, never into the box. */
const sentFromQueue = new Set<string>();
/** The request each one went out with, so the stream that refuses it can find it. */
const requestsFromQueue = new WeakMap<StreamChatRequest, QueuedSend>();

export function markSentFromQueue(item: QueuedSend, request?: StreamChatRequest): void {
  sentFromQueue.add(item.clientMessageId);
  if (request) requestsFromQueue.set(request, item);
}

export const wasSentFromQueue = (id: string): boolean => sentFromQueue.has(id);

/**
 * The queued question a refused request carried, with the reason it waits with at the head of its queue; `null` when
 * the request did not come from the queue, or the refusal shows in the thread as for any send.
 */
export function refusedQueuedSend(request: StreamChatRequest, error: unknown): { item: QueuedSend; reason: string } | null {
  const item = requestsFromQueue.get(request);
  if (!item) return null;
  const reason = chatExtension.queue.refusedReason(error);
  return reason ? { item, reason } : null;
}

/** The queued question this request was sent for, or null when it was typed. */
export const queuedItemOf = (request: StreamChatRequest): QueuedSend | null => requestsFromQueue.get(request) ?? null;

/** The message as the queue holds it, with what the open chat's box adds to it now. */
export const queuedItem = (message: QueuedMessage): QueuedSend => ({
  query: message.query,
  ...(message.attachments?.length ? { attachments: message.attachments } : {}),
  ...(message.mentionIds?.length ? { mentionIds: [...message.mentionIds] } : {}),
  ...chatExtension.queue.itemFields(message),
  ...(message.requestExtras ? { requestExtras: message.requestExtras } : {}),
  ...(message.turn ? { turn: message.turn } : {}),
  clientMessageId: newQueuedId(),
  queuedAt: Date.now(),
});

/**
 * Puts the message at the end of the slot's queue. Past the cap it is refused: its text goes back to the box (unless
 * the box still holds it) and a toast says why. Returns whether it was queued.
 */
export function queueSend(slotId: string, message: QueuedMessage): boolean {
  const slot = slotOf(slotId);
  if (!slot) return false;
  if (queuedWithPair(slotId) >= MAX_QUEUED_SENDS) {
    leaveForBox(boxSlotOf(slotId), { query: message.query });
    toast.error(i18n.t('chat.queue.full', { count: MAX_QUEUED_SENDS }));
    return false;
  }
  setQueue(slotId, [...queueOf(slot), queuedItem(message)]);
  return true;
}

/** How often this tab dropped what a chat had waiting: a message written there before a drop never comes back. */
const drops = new Map<string, number>();

/**
 * For a message whose chat may not be the open one by the time it can go, where a send would go. Called as it is
 * written; what it returns puts it in its own chat's queue, and it goes while the reader is there. One that `failed`
 * waits for Retry. A full queue takes it too, since it was sent before that chat was left.
 */
export function queueForReturn(slotId: string, item: QueuedSend): (failed?: string) => void {
  const { convId, durableRun } = slotOf(slotId) ?? {};
  const chatId = convId ?? durableRun?.sessionId;
  const sameSession = captureSession();
  const dropsBefore = drops.get(chatId);
  return (failed) => {
    if (!chatId || !sameSession() || drops.get(chatId) !== dropsBefore) return;
    // Its slot may have been dropped to make room for other chats: the chat's new one takes it, or the tab's copy alone.
    const id = slotOf(slotId) ? slotId : useChatStore.getState().getSlotByConvId(chatId)?.slotId;
    const waiting = queueOf(slotOf(id));
    const queue = [...(waiting.length > 0 ? waiting : heldSendsOf(chatId)), failed ? { ...item, failed } : item];
    if (id) setQueue(id, queue);
    keepHeldSends(chatId, queue);
  };
}

/** Takes the first question off the queue to send it; the caller puts it back with `requeueFirst` if it can't go. */
export function takeFirst(slotId: string): QueuedSend | null {
  const [first, ...rest] = queueOf(slotOf(slotId));
  if (!first || first.failed) return null;
  setQueue(slotId, rest);
  return first;
}

/** Back at the head: it could not go yet (it waits again), or it was refused (`failed`, and the queue waits on it). */
export function requeueFirst(slotId: string, item: QueuedSend, failed?: string): void {
  const queue = queueOf(slotOf(slotId)).filter((q) => q.clientMessageId !== item.clientMessageId);
  const back: QueuedSend = { ...item };
  delete back.steering;
  if (failed) back.failed = failed;
  else delete back.failed;
  setQueue(slotId, [back, ...queue]);
}

/**
 * The person can't run anything until an admin acts: what waits stays with its text, here and in the paired
 * slot, and the first says so, so the rest don't go out only to be refused. Retry sends them on, once an admin has acted.
 * The refusal's own reason is in the thread: it is not said again here.
 */
export function holdQueue(slotId: string): void {
  for (const id of [slotId, pairedSlotIdOf(slotId)]) {
    const first = id ? queueOf(slotOf(id))[0] : undefined;
    if (id && first && !first.failed) requeueFirst(id, first, i18n.t('chat.queue.heldAfterRefusal'));
  }
}

export function removeQueued(slotId: string, id: string): void {
  const queue = queueOf(slotOf(slotId));
  if (queue.some((q) => q.clientMessageId === id)) setQueue(slotId, queue.filter((q) => q.clientMessageId !== id));
}

/** Marks a question as handed to the running answer (or not any more, when the answer did not take it). */
export function markSteering(slotId: string, id: string, on: boolean): void {
  const queue = queueOf(slotOf(slotId));
  if (queue.some((q) => q.clientMessageId === id)) {
    setQueue(slotId, queue.map((q) => (q.clientMessageId === id ? { ...q, steering: on || undefined } : q)));
  }
}

/** A refused question tries again when the chat is next free. */
export function retryQueued(slotId: string, id: string): void {
  setQueue(
    slotId,
    queueOf(slotOf(slotId)).map((q) => {
      if (q.clientMessageId !== id) return q;
      const { failed: _failed, ...again } = q;
      return again;
    }),
  );
}

/** A question that could not go waits first in line above the box, with its files, even when the queue is full. */
export function giveBackWithFiles(slotId: string, message: QueuedMessage, failed?: string): void {
  const { query, attachments, mentionIds, requestExtras, turn } = message;
  requeueFirst(
    slotId,
    {
      query,
      ...(attachments?.length ? { attachments } : {}),
      ...(mentionIds?.length ? { mentionIds } : {}),
      ...(requestExtras ? { requestExtras } : {}),
      ...(turn ? { turn } : {}),
      clientMessageId: newQueuedId(),
      queuedAt: Date.now(),
    },
    failed,
  );
}

/**
 * A question the setup card lets go of waits above the box, with its files, instead of being lost: first in line,
 * since it was asked before what waits, and even when the queue is full.
 */
export function keepHeldQuestion({ slotId, question, attachments, mentionIds, turn }: HeldQuestion): void {
  if (!slotOf(slotId)) return;
  giveBackWithFiles(slotId, { query: question, attachments, mentionIds, turn });
  holdQueue(slotId);
}

/** Takes the question out of the queue and gives it back to the box, which the caller has checked is empty. */
export function editQueued(slotId: string, id: string): void {
  const slot = slotOf(slotId);
  const item = queueOf(slot).find((q) => q.clientMessageId === id);
  if (!slot || !item) return;
  removeQueued(slotId, id);
  chatExtension.queue.toBox(slot, item);
  leaveForBox(boxSlotOf(slotId), item, true);
}

export function clearQueue(slotId: string): void {
  if (queueOf(slotOf(slotId)).length > 0) setQueue(slotId, []);
}

/** Texts kept for the box, one paragraph each. */
export const joinKept = (...texts: (string | null | undefined)[]): string =>
  texts.filter((text): text is string => Boolean(text?.trim())).join('\n\n');

/** Deleted or archived: what this tab queued in the chat is dropped, so it never goes out on a return. */
export function dropQueuedFor(conversationId: string): void {
  const { slots } = useChatStore.getState();
  for (const [id, slot] of Object.entries(slots)) {
    const pair = chatExtension.queue.pairedSlotId(slots, id);
    if (slot.convId !== conversationId && (!pair || slots[pair]?.convId !== conversationId)) continue;
    clearQueue(id);
    if (slot.convId) keepHeldSends(slot.convId, []);
  }
  keepHeldSends(conversationId, []);
  drops.set(conversationId, (drops.get(conversationId) ?? 0) + 1);
}

/** Per person: the next one to sign in in this tab must not send what the last one queued in a chat both have. */
const heldKey = (conversationId: string): string =>
  ['ph-conv-held', getCurrentUserId(), conversationId].filter(Boolean).join(':');

function tabStorage(): Storage | null {
  try {
    return typeof window !== 'undefined' ? window.sessionStorage : null;
  } catch {
    return null;
  }
}

/**
 * This tab's copy of a chat's queue: it survives a reload of the tab, and a slot dropped once too many chats are open.
 * Per tab, so another tab never sends it too. Never throws.
 */
export function keepHeldSends(conversationId: string, queue: readonly QueuedSend[]): void {
  try {
    if (queue.length > 0) tabStorage()?.setItem(heldKey(conversationId), JSON.stringify(queue));
    else tabStorage()?.removeItem(heldKey(conversationId));
  } catch {
    // The queue works without storage, only not past a reload or a dropped slot.
  }
}

const isHeld = (value: unknown): value is QueuedSend =>
  Boolean(value) &&
  typeof (value as QueuedSend).query === 'string' &&
  typeof (value as QueuedSend).clientMessageId === 'string';

/** The tab's copy, oldest first. A copy holding one send rather than a list reads as a queue of one. */
export function heldSendsOf(conversationId: string): QueuedSend[] {
  try {
    const raw = tabStorage()?.getItem(heldKey(conversationId));
    const held: unknown = raw ? JSON.parse(raw) : null;
    const list = Array.isArray(held) ? held : held ? [held] : [];
    // Not cut at the cap: a held question, or one that came back, was kept past it.
    return list.filter(isHeld);
  } catch {
    return [];
  }
}
