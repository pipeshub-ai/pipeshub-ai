import { useMemo } from 'react';
import type { ThreadMessageLike } from '@assistant-ui/react';
import { getThreadMessagePlainText } from '../runtime';
import { useChatStore } from '../store';
import type { ChatSlot } from '../types';

/**
 * What is drawn of an older page per frame: so many messages, and about so many letters, a long answer alone. An
 * answer, with its steps, sources and actions, takes the time of several messages of people.
 */
export const OLDER_ROWS_PER_FRAME = 8;
const ROWS_OF_AN_ANSWER = 3;
const OLDER_LETTERS_PER_FRAME = 10_000;

const NO_MESSAGES: ThreadMessageLike[] = [];

/** Once the next frame is drawn. A page in the background draws none: there, after a moment. */
const frameDrawn = () =>
  new Promise<void>((resolve) => {
    const late = setTimeout(resolve, 100);
    requestAnimationFrame(() => {
      clearTimeout(late);
      setTimeout(resolve);
    });
  });

const placeOf = (rows: readonly { id?: string }[], drawnFrom: string | undefined): number =>
  drawnFrom === undefined ? 0 : Math.max(0, rows.findIndex((row) => row.id === drawnFrom));

/** Where the rows that are drawn next start, above the one at `from`. */
function stepAbove(rows: readonly ThreadMessageLike[], from: number): number {
  let at = from;
  let size = 0;
  let letters = 0;
  while (at > 0) {
    const row = rows[at - 1];
    size += row.role === 'assistant' ? ROWS_OF_AN_ANSWER : 1;
    letters += getThreadMessagePlainText(row).length;
    if (at < from && (size > OLDER_ROWS_PER_FRAME || letters > OLDER_LETTERS_PER_FRAME)) break;
    at -= 1;
  }
  // A question goes in with its answer: the two are one row of the list.
  while (at > 0 && rows[at].role === 'assistant') at -= 1;
  return at;
}

/**
 * Puts an older page in. `rows` is the thread with it, its first `fresh` rows are the new ones. The chat holds all of
 * them at once, so what the server says of one meanwhile (withheld, removed) finds it. They are drawn a few per frame,
 * the nearest to the reader first: drawn all at once, a page stopped the reader's scroll for a quarter of a second in a
 * long chat, and for longer on a slow computer. `pagination` goes in with the last: until then the page counts as loading.
 */
export async function putOlderRows(
  slotId: string,
  rows: ThreadMessageLike[],
  fresh: number,
  pagination: NonNullable<ChatSlot['messagePagination']>,
  patch: Partial<ChatSlot> = {},
): Promise<void> {
  const { updateSlot } = useChatStore.getState();
  let from = stepAbove(rows, fresh);
  updateSlot(slotId, { ...patch, messages: rows, ...(from > 0 ? { drawnFrom: rows[from].id } : { messagePagination: pagination }) });
  while (from > 0) {
    await frameDrawn();
    const slot = useChatStore.getState().slots[slotId];
    if (!slot) return;
    from = stepAbove(slot.messages, placeOf(slot.messages, slot.drawnFrom));
    // A chat read again meanwhile has a place of its own in the pages.
    const landed = slot.messagePagination?.isLoadingOlder ? { messagePagination: pagination } : {};
    updateSlot(slotId, from > 0 ? { drawnFrom: slot.messages[from].id } : { drawnFrom: undefined, ...landed });
  }
}

/** The part of a slot's `rows` that is on the page: all of them, or while an older page is drawn those from `drawnFrom` on. */
export function drawnRows<T extends { id?: string }>(rows: readonly T[], drawnFrom: string | undefined): readonly T[] {
  const at = placeOf(rows, drawnFrom);
  return at > 0 ? rows.slice(at) : rows;
}

/** The messages of a slot that are on the page. */
export function useDrawnMessages(slotId: string | null | undefined): readonly ThreadMessageLike[] {
  const messages = useChatStore((s) => (slotId ? s.slots[slotId]?.messages : undefined) ?? NO_MESSAGES);
  const drawnFrom = useChatStore((s) => (slotId ? s.slots[slotId]?.drawnFrom : undefined));
  return useMemo(() => drawnRows(messages, drawnFrom), [messages, drawnFrom]);
}
