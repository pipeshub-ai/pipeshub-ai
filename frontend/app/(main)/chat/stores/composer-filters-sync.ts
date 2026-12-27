import { useChatStore } from '@/chat/store';
import { useComposerFiltersStore } from './composer-filters-store';

/** A slot's composer filters go when the slot does (eviction, close, session end). */
useChatStore.subscribe((state, prev) => {
  if (state.slots === prev.slots) return;
  useComposerFiltersStore.getState().prune(new Set(Object.keys(state.slots)));
});
