'use client';

import { useEffect, useRef } from 'react';
import { useChatStore } from '@/chat/store';
import {
  EMPTY_COMPOSER_FILTERS,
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

/**
 * A new chat starts with no filters: opened from another conversation, from another place (assistant, agent or
 * project), or after the composer was left. Mount once per composer.
 */
export function useNewChatStartsEmpty(key: string): void {
  const prev = useRef(key);
  const current = useRef(key);
  useEffect(() => {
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
