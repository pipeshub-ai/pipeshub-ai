import { useCallback, useEffect, useRef } from 'react';
import { chatExtension } from '@/config';
import { useChatStore } from '@/app/(main)/chat/store';
import type { AttachmentRef } from '@/app/(main)/chat/types';

/** `toEdit`: the person took it back to change it. */
type GiveText = (text: string, toEdit?: boolean) => void;

/**
 * Ties the composer's box to the slot: a text given back (an edited queued question, a refused send) goes to the box
 * with its files, and the slot knows whether the box holds text, so a queued question is edited only into an empty one.
 * Queued questions never sit in the box. Texts given back to the paired slot come into this box too.
 */
export function useQueuedSendComposer(
  slotId: string | null | undefined,
  text: string,
  giveText: GiveText,
  giveFiles?: (files: AttachmentRef[]) => void,
): void {
  const hasText = text.trim().length > 0;
  useEffect(() => {
    if (slotId && useChatStore.getState().slots[slotId]) useChatStore.getState().updateSlot(slotId, { composerHasText: hasText });
  }, [slotId, hasText]);

  const pairedId = useChatStore((s) => (slotId ? chatExtension.queue.pairedSlotId(s.slots, slotId) : null));
  useRestoredText(slotId, giveText, giveFiles);
  useRestoredText(pairedId, giveText, giveFiles);
}

/** One slot's text for the box, taken once. */
function useRestoredText(
  slotId: string | null | undefined,
  giveText: GiveText,
  giveFiles?: (files: AttachmentRef[]) => void,
): void {
  const restore = useChatStore((s) => (slotId ? s.slots[slotId]?.composerRestore ?? null : null));

  useEffect(() => {
    if (!slotId || restore === null) return;
    const { composerRestoreFiles: files, composerRestoreToEdit: toEdit } = useChatStore.getState().slots[slotId] ?? {};
    if (toEdit) giveText(restore, true);
    else giveText(restore);
    if (files) giveFiles?.(files);
    useChatStore.getState().updateSlot(slotId, { composerRestore: null, composerRestoreFiles: null, composerRestoreToEdit: false });
  }, [slotId, restore, giveText, giveFiles]);
}

const opensWith = (text: string, lines: string): boolean => text === lines || text.startsWith(`${lines}\n`);
/** `lines` stand in `text` as they are, not as part of a longer line. */
const holds = (text: string, lines: string): boolean => `\n${text}\n`.includes(`\n${lines}\n`);
const onLines = (...texts: string[]): string => texts.filter(Boolean).join('\n');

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
  const commits = useRef(0);
  useEffect(() => {
    if (!opensWith(text, back.current)) back.current = '';
    typing.current = focused;
    commits.current += 1;
  });
  useEffect(
    () => () => {
      commits.current = 0;
    },
    [],
  );

  return useCallback((given: string, toEdit = false) => {
    const before = back.current;
    const next = typing.current && !toEdit ? '\n' : '';
    // A box just put up shows its chat's stored draft: what the slot kept of a box before it is that draft, or another's.
    const alone = commits.current <= 1;
    change((held) => {
      // The box's own draft, kept twice when the box was torn down.
      if (held && holds(given, held)) return given;
      if (holds(held, given) || (held && alone)) return held;
      const earlier = opensWith(held, before) ? before : '';
      const since = held.slice(earlier.length).replace(/^\n/, '');
      return onLines(earlier, given, since) + (since ? '' : next);
    });
    back.current = onLines(before, given);
  }, [change]);
}
