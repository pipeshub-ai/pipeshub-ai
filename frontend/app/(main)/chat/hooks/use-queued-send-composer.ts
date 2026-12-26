import { useEffect, type Dispatch, type SetStateAction } from 'react';
import { chatExtension } from '@/config';
import { useChatStore } from '@/app/(main)/chat/store';

/**
 * Ties the composer's box to the slot: a text given back (an edited queued question, a refused send) goes into the box,
 * before what was typed there since, and the slot knows whether the box holds text, so a queued question is edited only
 * into an empty one that is free. Queued questions never sit in the box. Texts given back to the paired slot come into this box too.
 * While `paused` (the box holds an earlier question being edited) a text given back waits on its slot.
 */
export function useQueuedSendComposer(
  slotId: string | null | undefined,
  text: string,
  setText: Dispatch<SetStateAction<string>>,
  paused = false,
): void {
  // An edit holds the box also while its text is empty: a second question given back would replace the one that waits.
  const hasText = paused || text.trim().length > 0;
  useEffect(() => {
    if (slotId && useChatStore.getState().slots[slotId]) useChatStore.getState().updateSlot(slotId, { composerHasText: hasText });
  }, [slotId, hasText]);

  const pairedId = useChatStore((s) => (slotId ? chatExtension.queue.pairedSlotId(s.slots, slotId) : null));
  useRestoredText(slotId, setText, paused);
  useRestoredText(pairedId, setText, paused);
}

/** `text` before what the box holds by now; once only, when the box has it already. */
const withGivenBack = (text: string, current: string): string =>
  !current.trim() ? text : `\n${current}\n`.includes(`\n${text}\n`) ? current : `${text}\n${current}`;

/** One slot's text for the box. */
function useRestoredText(
  slotId: string | null | undefined,
  setText: Dispatch<SetStateAction<string>>,
  paused: boolean,
): void {
  const restore = useChatStore((s) => (slotId ? s.slots[slotId]?.composerRestore ?? null : null));

  useEffect(() => {
    if (!slotId || restore === null || paused) return;
    // On the box as it is by then: a draft restored in the same commit (`useComposerDraft`) counts.
    if (restore) setText((current) => withGivenBack(restore, current));
    useChatStore.getState().updateSlot(slotId, { composerRestore: null });
  }, [slotId, restore, setText, paused]);
}
