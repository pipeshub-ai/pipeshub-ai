'use client';

import { useEffect, useRef } from 'react';
import { toast } from '@/lib/store/toast-store';
import { useChatStore } from '@/chat/store';
import { useComposerFilterGroups } from '@/config';
import {
  EMPTY_COMPOSER_FILTERS,
  composerValueCount,
  isNewChatKey,
  useComposerFiltersStore,
  type ComposerFilters,
} from '@/chat/stores/composer-filters-store';
import '@/chat/stores/composer-filters-sync';

/** The active conversation's composer filters and the key they are stored under. */
export function useComposerFilters(): { key: string; filters: ComposerFilters } {
  const activeSlotId = useChatStore((s) => s.activeSlotId);
  const newChatKey = useComposerFiltersStore((s) => s.newChatKey);
  const key = activeSlotId || newChatKey;
  const filters = useComposerFiltersStore((s) => s.bySlot[key] ?? EMPTY_COMPOSER_FILTERS);
  return { key, filters };
}

/** The toast offering to undo "Clear all". It goes as soon as anything is chosen again, so Undo is always exactly the filters from before. */
let undoToastId: string | null = null;

export function holdUndoToast(id: string): void {
  undoToastId = id;
}

export function releaseUndoToast(): void {
  undoToastId = null;
}

/** Every value chosen in the active conversation's filters, extra groups from `@/config` included. */
export function useComposerFilterCount(): number {
  const { filters } = useComposerFilters();
  const extras = useComposerFilterGroups({ query: '', open: false });
  const count = composerValueCount(filters) + extras.chosen.length;
  useEffect(() => {
    if (count > 0 && undoToastId) {
      toast.dismiss(undoToastId);
      undoToastId = null;
    }
  }, [count]);
  return count;
}

/**
 * A new chat starts with no filters: opened from another conversation, from another place (assistant, agent or
 * project), or after the composer was left. Mount once per composer.
 */
export function useNewChatStartsEmpty(key: string): void {
  const prev = useRef(key);
  const current = useRef(key);
  useEffect(() => {
    // Undo restores the conversation it was made in; once another one is active (the first question adopted the
    // new chat, New chat, or another conversation) it would refill filters the user no longer sees.
    if (prev.current !== key && undoToastId) {
      toast.dismiss(undoToastId);
      undoToastId = null;
    }
    useComposerFiltersStore.getState().onActiveKeyChange(prev.current, key);
    prev.current = key;
    current.current = key;
  }, [key]);
  useEffect(
    () => () => {
      const last = current.current;
      if (isNewChatKey(last)) useComposerFiltersStore.getState().clear(last);
    },
    [],
  );
}
