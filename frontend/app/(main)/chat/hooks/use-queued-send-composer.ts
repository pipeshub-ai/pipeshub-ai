import { useCallback, useEffect, useRef } from 'react';
import { chatExtension } from '@/config';
import { useChatStore } from '@/app/(main)/chat/store';
import type { AttachmentRef } from '@/app/(main)/chat/types';
import { holds, onLines } from '@/app/(main)/chat/utils/composer-draft';
import { showsBox, textsForBox } from '@/app/(main)/chat/utils/queued-send';

/** `toEdit`: the person took it back to change it. */
type GiveText = (text: string, toEdit?: boolean) => void;

/**
 * Ties the composer's box to the slot: a text given back (an edited queued question, a refused send) goes to the box
 * with its files, and the slot knows whether the box holds text, so a queued question is edited only into an empty one
 * that is free. Queued questions never sit in the box. Texts given back to the paired slot come into this box too.
 * While `paused` (the box holds an earlier question being edited) a text given back waits on its slot.
 */
export function useQueuedSendComposer(
  slotId: string | null | undefined,
  text: string,
  giveText: GiveText,
  giveFiles?: (files: AttachmentRef[]) => void,
  paused = false,
): void {
  // An edit holds the box also while its text is empty: a second question given back would replace the one that waits.
  const hasText = paused || text.trim().length > 0;
  useEffect(() => {
    if (slotId && useChatStore.getState().slots[slotId]) useChatStore.getState().updateSlot(slotId, { composerHasText: hasText });
  }, [slotId, hasText]);

  useEffect(() => (slotId ? showsBox(slotId) : undefined), [slotId]);

  const pairedId = useChatStore((s) => (slotId ? chatExtension.queue.pairedSlotId(s.slots, slotId) : null));
  useRestoredText(slotId, giveText, giveFiles, paused);
  useRestoredText(pairedId, giveText, giveFiles, paused);
}

/** One slot's text for the box, taken once. */
function useRestoredText(
  slotId: string | null | undefined,
  giveText: GiveText,
  giveFiles: ((files: AttachmentRef[]) => void) | undefined,
  paused: boolean,
): void {
  const restore = useChatStore((s) => (slotId ? s.slots[slotId]?.composerRestore ?? null : null));

  useEffect(() => {
    if (!slotId || restore === null || paused) return;
    const slot = useChatStore.getState().slots[slotId];
    if (slot?.composerRestore == null) return;
    for (const given of textsForBox(slot)) {
      if (slot.composerRestoreToEdit) giveText(given, true);
      else giveText(given);
    }
    if (slot.composerRestoreFiles) giveFiles?.(slot.composerRestoreFiles);
    useChatStore.getState().updateSlot(slotId, {
      composerRestore: null,
      composerRestoreTexts: undefined,
      composerRestoreFiles: null,
      composerRestoreToEdit: false,
    });
  }, [slotId, restore, giveText, giveFiles, paused]);
}

const opensWith = (text: string, lines: string): boolean => text === lines || text.startsWith(`${lines}\n`);

/**
 * Puts a text given back in the box beside what it holds: on a line of its own, after what came back before it and
 * before what was typed since. With the focus in the box (`focused`) the next line is begun too, or the next word typed
 * would stick to it; not behind a text taken back to be edited. `change` gets the box's text as it is by then, a draft
 * restored in the same commit included.
 */
export function useGiveBack(
  text: string,
  change: (next: (held: string) => string) => void,
  focused: boolean,
): GiveText {
  // What came back and still opens the box.
  const back = useRef('');
  const typing = useRef(focused);
  useEffect(() => {
    if (!opensWith(text, back.current)) back.current = '';
    typing.current = focused;
  });

  return useCallback((given: string, toEdit = false) => {
    const before = back.current;
    const next = typing.current && !toEdit ? '\n' : '';
    change((held) => {
      // The box's own draft, kept twice when the box was torn down.
      if (held && holds(given, held)) return given;
      if (holds(held, given)) return held;
      const earlier = opensWith(held, before) ? before : '';
      const since = held.slice(earlier.length).replace(/^\n/, '');
      return onLines(earlier, given, since) + (since ? '' : next);
    });
    back.current = onLines(before, given);
  }, [change]);
}
